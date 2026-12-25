# Author session: ses_d54d7b311ffdALMNVJRR8RVEfu
# Builds dist\vmic.exe (PyInstaller) and dist\vmic-setup-<version>.exe (Inno Setup).
param(
    [string]$Python = 'C:\LunarProjects\OC-Lab\.venv\Scripts\python.exe',
    [string]$Iscc = 'C:\Program Files (x86)\Inno Setup 6\ISCC.exe'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

& $Python -m PyInstaller --noconfirm --clean --onefile --console --name vmic --distpath (Join-Path $root 'dist') --workpath (Join-Path $root 'build') --specpath (Join-Path $root 'build') (Join-Path $root 'vmic.py')
if ($LASTEXITCODE -ne 0) { throw 'PyInstaller failed' }

& $Iscc (Join-Path $root 'installer.iss')
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup failed' }

Get-ChildItem (Join-Path $root 'dist') | Select-Object Name, Length, LastWriteTime | Format-Table -AutoSize
