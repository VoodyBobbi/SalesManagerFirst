param(
    [Parameter(Mandatory=$true)][string]$Exe,
    [ValidateRange(1,4)][int]$Parallel=2,
    [switch]$Legacy,
    [switch]$RequireComplete
)
$ErrorActionPreference='Stop'
$repo=Split-Path -Parent $PSScriptRoot
$source=(Resolve-Path -LiteralPath $Exe).Path
$runId=[DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss')+'-'+[Guid]::NewGuid().ToString('N').Substring(0,8)
$root=Join-Path $repo ('build\release-acceptance\'+$runId)
$portable=Join-Path $root 'standalone'
New-Item -ItemType Directory -Path $portable -Force | Out-Null
$runtimeTemp=Join-Path $root 'runtime-temp'
New-Item -ItemType Directory -Path $runtimeTemp -Force | Out-Null
$hash=(Get-FileHash -LiteralPath $source -Algorithm SHA256).Hash
$geography=Get-Content -Encoding UTF8 -Raw -LiteralPath (Join-Path $repo 'sales_manager\research\geography.py')
$countries=@([regex]::Matches($geography, "(?m)^    '([^']+)': Region\(") | ForEach-Object {$_.Groups[1].Value})
if($countries.Count -ne 10){throw 'Expected ten supported regions.'}

$cases=@([pscustomobject]@{name='all'; args=''})
for($i=0; $i -lt $countries.Count; $i++){
    $cases+=[pscustomobject]@{name=('country-{0:00}' -f $i);args=('--countries '+$countries[$i])}
}
$cases+=[pscustomobject]@{name='mixed';args=('--countries '+($countries[0..2] -join ' '))}
$cases+=[pscustomobject]@{name='non-russia';args=('--countries '+($countries[1..($countries.Count-1)] -join ' '))}
$cases+=[pscustomobject]@{name='cancel';args=('--countries '+$countries[0]+' --cancel-after 8')}

$environment=@{
    PATH=$env:WINDIR+'\System32;'+$env:WINDIR
    PYTHONPATH=''
    PYTHONHOME=''
    TEMP=$runtimeTemp
    TMP=$runtimeTemp
    QT_QPA_PLATFORM='offscreen'
    QT_QPA_FONTDIR=(Join-Path $env:WINDIR 'Fonts')
}
$report=@{}
$active=@()

function Receive-Runs($runs, [switch]$Wait){
    do {
        $remaining=@()
        foreach($run in $runs){
            if(-not $run.process.HasExited){$remaining+=$run; continue}
            $run.process.WaitForExit()
            $path=Join-Path $run.directory 'result.json'
            $result=$null
            if(Test-Path -LiteralPath $path){
                $result=Get-Content -Raw -Encoding UTF8 -LiteralPath $path | ConvertFrom-Json
            }
            $report[$run.name]=[ordered]@{exit_code=$run.process.ExitCode;result=$result}
            Write-Host ($run.name+' exit='+$run.process.ExitCode+' rows='+@($result.rows).Count+' seconds='+$result.seconds)
        }
        $runs=$remaining
        if($Wait -and $runs.Count){Start-Sleep -Seconds 1}
    } while($Wait -and $runs.Count)
    $runs
}

$saved=@{}
try {
    foreach($name in $environment.Keys){
        $saved[$name]=[Environment]::GetEnvironmentVariable($name, 'Process')
        [Environment]::SetEnvironmentVariable($name, $environment[$name], 'Process')
    }
    Write-Host ('Acceptance results: '+$root)
    foreach($case in $cases){
        while($active.Count -ge $Parallel){
            Start-Sleep -Seconds 1
            $active=@(Receive-Runs $active)
        }
        $directory=Join-Path $root $case.name
        $arguments='--market-smoke-test "'+$directory+'" '+$case.args
        if(-not $Legacy){$arguments+=' --profile-layout'}
        $process=Start-Process -FilePath $source -ArgumentList $arguments -WorkingDirectory $portable -WindowStyle Hidden -PassThru
        $active+=[pscustomobject]@{name=$case.name;directory=$directory;process=$process}
    }
    $active=@(Receive-Runs $active -Wait)

    $all=Join-Path $root 'all'
    $cold=Join-Path $all 'result.json'
    if(Test-Path -LiteralPath $cold){
        Copy-Item -LiteralPath $cold -Destination (Join-Path $all 'cold.json')
        $arguments='--market-smoke-test "'+$all+'"'
        if(-not $Legacy){$arguments+=' --profile-layout'}
        $process=Start-Process -FilePath $source -ArgumentList $arguments -WorkingDirectory $portable -WindowStyle Hidden -PassThru
        $active=@(Receive-Runs @([pscustomobject]@{name='warm';directory=$all;process=$process}) -Wait)
    }
    $completedCases=@($report.Keys | Where-Object {$_ -ne 'cancel'} | Sort-Object)
    $incomplete=@($completedCases | Where-Object {@($report[$_].result.rows).Count -ne 10})
    $missingCoverage=[ordered]@{}
    $neutralScores=[ordered]@{}
    foreach($name in $completedCases){
        $result=$report[$name].result
        $missing=@($result.countries | Where-Object {$_ -notin $result.countries_with_ranked_evidence})
        if($missing.Count){$missingCoverage[$name]=$missing}
        $neutralScores[$name]=@($result.rows | Where-Object {$_.demand_percent -eq 50}).Count
    }
    $summary=[ordered]@{exe_sha256=$hash;path=$root;legacy=[bool]$Legacy;incomplete_top_10=$incomplete;
        missing_country_coverage=$missingCoverage;neutral_scores=$neutralScores;runs=$report}
    $summary | ConvertTo-Json -Depth 30 | Set-Content -Encoding UTF8 -LiteralPath (Join-Path $root 'matrix.json')
    if($report.Values | Where-Object {$_.exit_code -ne 0 -or -not $_.result.ok}){
        throw 'Windows diagnostics returned failures. See matrix.json.'
    }
    $missingSingleCountry=@($missingCoverage.Keys | Where-Object {$_ -like 'country-*'})
    if($RequireComplete -and ($report.Count -ne ($cases.Count+1) -or $incomplete.Count -or $missingSingleCountry.Count)){
        throw 'Market acceptance requires ten rows per run and evidence in each single-country case. See matrix.json.'
    }
} finally {
    foreach($name in $saved.Keys){[Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')}
}
