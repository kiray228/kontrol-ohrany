# Сменить токен Telegram-бота на сервере, не показывая его на экране и не сохраняя в истории.
#
#   powershell -ExecutionPolicy Bypass -File deploy\set-bot-token.ps1 -Server ubuntu@АДРЕС_СЕРВЕРА
#
# -Server — то, что вы пишете после ssh (адрес или имя из ~/.ssh/config).
# Токен берите в @BotFather: /mybots → бот → API Token (после Revoke — новый).
param([Parameter(Mandatory = $true)][string]$Server)

$secure = Read-Host "Новый токен бота (ввод скрыт)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr).Trim()
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}
if ($token -notmatch '^\d{5,}:[A-Za-z0-9_-]{30,}$') {
    Write-Host "Это не похоже на токен бота (вид: 123456789:AA...). Ничего не изменено." -ForegroundColor Red
    exit 1
}
$token | ssh $Server "sudo /srv/kontrol-ohrany/app/deploy/set-env.sh BOT_TOKEN"
if ($LASTEXITCODE -eq 0) {
    Write-Host "Готово: бот на сервере перезапущен с новым токеном." -ForegroundColor Green
} else {
    Write-Host "Не получилось (код $LASTEXITCODE). Проверьте адрес сервера и вход по SSH." -ForegroundColor Red
}
