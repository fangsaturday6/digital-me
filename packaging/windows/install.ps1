# 装到当前用户自己的目录，不要管理员权限。重装 = 升级：程序整个换新，users 里的资料不动。
$ErrorActionPreference = 'Stop'
$src = Split-Path -Parent $MyInvocation.MyCommand.Path
$dst = Join-Path $env:LOCALAPPDATA 'me'
Write-Host '正在安装，请稍等…'
# 只停这个目录里跑着的程序（旧版 me 自己）
Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith("$dst\", 'OrdinalIgnoreCase') } | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1
New-Item -ItemType Directory -Force $dst | Out-Null
foreach ($d in 'core', 'runtime') {
  robocopy "$src\$d" "$dst\$d" /MIR /NFL /NDL /NJH /NJS /NP /R:2 /W:1 | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "拷贝 $d 没成功" }
}
robocopy "$src\users" "$dst\users" /E /XO /NFL /NDL /NJH /NJS /NP | Out-Null
Copy-Item "$src\uninstall.ps1", "$src\LICENSE", "$src\VERSION" $dst -Force
$py = "$dst\runtime\python\pythonw.exe"
$ws = New-Object -ComObject WScript.Shell
function Link($path, $more) {
  $l = $ws.CreateShortcut($path); $l.TargetPath = $py; $l.Arguments = "-X utf8 -m core start$more"; $l.WorkingDirectory = $dst; $l.Save()
}
Link (Join-Path ([Environment]::GetFolderPath('Desktop')) 'me.lnk') ''
Link (Join-Path ([Environment]::GetFolderPath('Programs')) 'me.lnk') ''
Link (Join-Path ([Environment]::GetFolderPath('Startup')) 'me.lnk') ' --quiet'
Start-Process $py -ArgumentList '-X utf8 -m core start' -WorkingDirectory $dst
Write-Host '装好了，浏览器会自动打开。以后双击桌面上的 me。'
Start-Sleep -Seconds 4
exit 0
