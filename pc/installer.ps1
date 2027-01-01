# Setter opp PC-en som hjelper for render-tjenesten. Trenger ikke administrator.
#   powershell -ExecutionPolicy Bypass -File pc\installer.ps1            (oppsett og oppgradering)
#   powershell -ExecutionPolicy Bypass -File pc\installer.ps1 -Fjern     (fjerner alt)
param(
    [string]$Url = 'http://192.168.1.215:8765',
    [string]$Data = 'B:\',
    [string]$Blender = 'C:\Program Files\Blender Foundation\Blender 5.3\blender.exe',
    [switch]$Fjern,
    [switch]$UtenStart
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$mappe = Join-Path $env:LOCALAPPDATA 'blender-hjelper'
$config = Join-Path $mappe 'config.json'
$snarvei = Join-Path ([Environment]::GetFolderPath('Startup')) 'Blender-hjelper.lnk'

Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*pc.hjelper*' } |
    ForEach-Object { taskkill /F /T /PID $_.ProcessId | Out-Null }
if ($Fjern) {
    Remove-Item $snarvei, $mappe -Recurse -Force -ErrorAction SilentlyContinue
    Write-Output 'Fjernet.'
    exit 0
}

if (-not (Test-Path $Blender)) { throw "Fant ikke Blender: $Blender" }
$pythonw = Join-Path (Split-Path -Parent (& py -3 -c 'import sys; print(sys.executable)')) 'pythonw.exe'
if (-not (Test-Path $pythonw)) { throw "Fant ikke pythonw.exe: $pythonw" }

New-Item -ItemType Directory -Force $mappe | Out-Null
if (-not (Test-Path $config)) {
    $tall = New-Object byte[] 32
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($tall)
    $token = -join ($tall | ForEach-Object { $_.ToString('x2') })
    @{ url = $Url; token = $token; data = $Data; blender = $Blender } | ConvertTo-Json | Set-Content $config -Encoding UTF8
    Write-Output "Ny noekkel er lagret i $config. Den samme skal staa som PC_TOKEN i malen paa Unraid. Den vises ikke her."
}

$s = (New-Object -ComObject WScript.Shell).CreateShortcut($snarvei)
$s.TargetPath = $pythonw
$s.Arguments = "-m pc.hjelper `"$config`""
$s.WorkingDirectory = $repo
$s.Save()
if (-not $UtenStart) { Start-Process $pythonw -ArgumentList "-m pc.hjelper `"$config`"" -WorkingDirectory $repo }
Write-Output "Hjelperen starter naar du logger inn. Logg: $(Join-Path $mappe 'hjelper.log')"
