# Read-only diagnostics (safe without approval)

```powershell
Get-ComputerInfo | Select-Object WindowsProductName, WindowsVersion, OsBuildNumber
Get-PSDrive C
Get-Process | Sort-Object CPU -Descending | Select-Object -First 10
Get-Service Audiosrv, WlanSvc | Select-Object Name, Status
Get-NetAdapter | Select-Object Name, Status, LinkSpeed
Get-WinEvent -LogName Application -MaxEvents 20 | Select-Object TimeCreated, Id, LevelDisplayName, Message
ipconfig /all
```

Approval first: `sfc /scannow`, DISM repair, driver changes, registry
edits, deleting files, restarting the PC.
