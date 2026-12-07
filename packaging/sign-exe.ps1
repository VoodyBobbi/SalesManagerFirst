param(
    [Parameter(Mandatory=$true)][string]$Exe,
    [Parameter(Mandatory=$true)][ValidatePattern('^[A-Fa-f0-9]{40}$')][string]$Thumbprint,
    [string]$TimestampUrl='http://timestamp.digicert.com',
    [string]$SignTool='signtool.exe'
)
$ErrorActionPreference='Stop'
& $SignTool sign /sha1 $Thumbprint /fd SHA256 /tr $TimestampUrl /td SHA256 $Exe
if($LASTEXITCODE -ne 0){throw 'SignTool failed.'}
$signature=Get-AuthenticodeSignature -FilePath $Exe
if($signature.Status -ne 'Valid' -or -not $signature.TimeStamperCertificate){
    throw 'Authenticode signature or trusted timestamp is missing or invalid.'
}
& $SignTool verify /pa /tw $Exe
if($LASTEXITCODE -ne 0){throw 'SignTool signature and timestamp verification failed.'}
