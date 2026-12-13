param(
    [string]$Title = "TWRP build",
    [string]$Message = "Finished",
    [string]$Level = "Info"
)
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$icon = [System.Drawing.SystemIcons]::Information
if ($Level -eq "Error") { $icon = [System.Drawing.SystemIcons]::Error }
$n = New-Object System.Windows.Forms.NotifyIcon
$n.Icon = $icon
$n.Visible = $true
$n.ShowBalloonTip(15000, $Title, $Message, [System.Windows.Forms.ToolTipIcon]::$Level)
Start-Sleep -Seconds 6
$n.Dispose()
