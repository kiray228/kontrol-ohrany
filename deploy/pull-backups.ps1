# Копии с сервера на этот компьютер: последняя ночная копия базы и новые фотографии.
# Нужна на случай, если пропадёт сам сервер: его ночные копии лежат на нём же.
#
# Скачать сейчас:
#   powershell -ExecutionPolicy Bypass -File deploy\pull-backups.ps1 -Server ubuntu@АДРЕС_СЕРВЕРА
# Скачивать каждый день (задача в Планировщике заданий Windows, от имени текущего пользователя):
#   powershell -ExecutionPolicy Bypass -File deploy\pull-backups.ps1 -Server ubuntu@АДРЕС_СЕРВЕРА -Install
#
# -Server     — то, что вы пишете после ssh; вход по ключу, без пароля.
# -Key        — путь к ключу SSH, если он не стандартный (~/.ssh/id_*).
# -KnownHosts — свой файл known_hosts, если сервер записан не в ~/.ssh/known_hosts.
# -Dest       — куда складывать (по умолчанию папка backups\server в папке программы):
#               db\oxrana-*.db.gz — копии базы (хранятся -Keep последних), media\ — все фотографии.
# -At         — во сколько запускать задачу (по умолчанию 09:00; если компьютер был выключен,
#               задача выполнится при включении).
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$Key = "",
    [string]$KnownHosts = "",
    [string]$Dest = "",
    [int]$Keep = 30,
    [string]$AppDir = "/srv/kontrol-ohrany",
    [switch]$Install,
    [string]$At = "09:00"
)
$ErrorActionPreference = "Stop"
if (-not $Dest) { $Dest = Join-Path (Split-Path -Parent $PSScriptRoot) "backups\server" }
$TaskName = "Контроль охраны — копии с сервера"

if ($Install) {
    $argsList = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                  "-File", "`"$PSCommandPath`"", "-Server", $Server, "-Dest", "`"$Dest`"", "-Keep", $Keep)
    if ($Key) { $argsList += @("-Key", "`"$Key`"") }
    if ($KnownHosts) { $argsList += @("-KnownHosts", "`"$KnownHosts`"") }
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ($argsList -join " ")
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force `
        -Description "Контроль охраны: каждый день скачивает копию базы и новые фотографии с сервера в $Dest" | Out-Null
    Write-Host "Задача «$TaskName» создана: каждый день в $At, копии в $Dest" -ForegroundColor Green
    exit 0
}

$opts = @("-o", "BatchMode=yes", "-o", "ConnectTimeout=20")
if ($Key) { $opts += @("-i", $Key) }
if ($KnownHosts) { $opts += @("-o", "UserKnownHostsFile=$KnownHosts") }

$dbDir = Join-Path $Dest "db"
New-Item -ItemType Directory -Force -Path $Dest, $dbDir | Out-Null
$log = Join-Path $Dest "pull.log"
function Write-Log([string]$text) {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $text" | Add-Content -Encoding UTF8 -Path $log
    Write-Host $text
}

$stateFile = Join-Path $Dest "last_pull.txt"
$since = 0
if (Test-Path $stateFile) { $since = [int64]((Get-Content $stateFile -Raw).Trim()) }
$incoming = Join-Path $Dest "incoming"
try {
    # -n: ssh не читает ввод (в скрытом окне Планировщика он иначе ждёт его бесконечно)
    $remote = (& ssh -n @opts $Server "sudo bash $AppDir/app/deploy/export-backup.sh $since" | Select-Object -Last 1)
    if ($LASTEXITCODE -ne 0 -or -not $remote) { throw "сервер не подготовил архив (код $LASTEXITCODE)" }
    $remote = $remote.Trim()

    if (Test-Path $incoming) { Remove-Item -Recurse -Force $incoming }
    New-Item -ItemType Directory -Path $incoming | Out-Null
    $archive = Join-Path $incoming "export.tar"
    & scp @opts -q "${Server}:$remote" $archive
    $scpCode = $LASTEXITCODE
    & ssh -n @opts $Server "rm -f '$remote'"
    if ($scpCode -ne 0) { throw "не удалось скачать архив (код $scpCode)" }

    & tar.exe -xf $archive -C $incoming
    if ($LASTEXITCODE -ne 0) { throw "архив повреждён (код $LASTEXITCODE)" }
    $db = Get-ChildItem -Path $incoming -Filter "oxrana-*.db.gz" | Select-Object -First 1
    if (-not $db) { throw "в архиве нет копии базы" }
    Move-Item -Force -Path $db.FullName -Destination (Join-Path $dbDir $db.Name)
    & tar.exe -xf (Join-Path $incoming "media.tar") -C $Dest
    if ($LASTEXITCODE -ne 0) { throw "не удалось распаковать фотографии (код $LASTEXITCODE)" }
    $newPhotos = (& tar.exe -tf (Join-Path $incoming "media.tar") | Where-Object { $_ -notmatch '/$' }).Count

    Set-Content -Encoding ascii -Path $stateFile -Value (Get-Content (Join-Path $incoming "exported_at") -Raw).Trim()
    Get-ChildItem -Path $dbDir -Filter "oxrana-*.db.gz" | Sort-Object Name -Descending |
        Select-Object -Skip $Keep | Remove-Item -Force
    Remove-Item -Recurse -Force $incoming
    Write-Log "Готово: копия базы $($db.Name), новых фотографий: $newPhotos"
} catch {
    Write-Log "ОШИБКА: $($_.Exception.Message)"
    exit 1
}
