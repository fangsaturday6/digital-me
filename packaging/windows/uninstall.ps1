# 卸载：停掉、删程序和快捷方式。users 里的资料留着，要不要删由本人决定。
$dst = Join-Path $env:LOCALAPPDATA 'me'
Get-Process | Where-Object { $_.Path -and $_.Path.StartsWith("$dst\", 'OrdinalIgnoreCase') } | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1
foreach ($f in 'Desktop', 'Programs', 'Startup') { Remove-Item (Join-Path ([Environment]::GetFolderPath($f)) 'me.lnk') -ErrorAction SilentlyContinue }
foreach ($d in 'core', 'runtime') { Remove-Item "$dst\$d" -Recurse -Force -ErrorAction SilentlyContinue }
Write-Host "已卸载。你的资料还在 $dst\users"
Start-Sleep -Seconds 4
