# Sales Manager First

Приложение для Windows 11 x64. Версия 1.4.27. Запустите [SalesManagerFirst.exe](dist/SalesManagerFirst.exe). Готовая сборка содержит Python.

## Как пользоваться

1. На вкладке «Рынок» выберите страны и нажмите «Найти товары». Источники и периоды данных доступны в колонке «Подтверждения».
2. Выберите товар или введите свой на вкладке «Компании». Нажмите «Найти компании» и проверьте основания подбора.
3. Выберите компанию и нажмите «Отправить УТП». Проверьте черновик и адрес перед подтверждением отправки.

Для поиска нужен интернет. Открытые источники можно использовать без API-ключей. Для писем укажите адрес Gmail и пароль приложения во вкладке «Настройки». Ответы проверяются через «Компании» → «Ещё» → «Проверить ответы». Почтовый сценарий проверен с подменой сети. Обмен письмами через реальный Gmail в финальной сборке пока не подтверждён.

## Данные и проверка

База `sales.sqlite3` и журнал `logs\app.log` находятся в `%LOCALAPPDATA%\Argon\SalesManagerFirst`. [Результаты проверки сборки](TEST_REPORT.md).

## Сборка из исходников

Установите Python 3.12 x64. В PowerShell из папки проекта выполните команды по порядку. К сборке переходите после успешного `pytest`.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
if ($LASTEXITCODE -ne 0) { throw 'pytest failed' }
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\packaging\build.ps1
if ($LASTEXITCODE -ne 0) { throw 'Build failed' }
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\packaging\verify-exe.ps1
Get-FileHash .\dist\SalesManagerFirst.exe -Algorithm SHA256
```

Сверьте полученный SHA-256 со строкой для EXE в `dist/SHA256SUMS.txt`. [Финальное ТЗ и критерии приёмки](FINAL_SPEC.md).

## Резерв статистики

При временном сбое источника программа может использовать ранее загруженную статистику по выбранному рынку, если её период ещё подходит. [Источники и лицензии данных](DATA_SOURCES.md).
