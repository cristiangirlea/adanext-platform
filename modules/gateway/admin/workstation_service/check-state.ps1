# Windows PowerShell. Called only with a literal local path, never a command string.
param([Parameter(Mandatory)][string]$Folder, [switch]$Create)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
. "$PSScriptRoot/permissions.ps1"
trap [IO.InvalidDataException] {
    Write-Output $_.Exception.Message
    exit 1
}
function Stop-Inspection($path, $reason, $failure) {
    # Only a transient child known to the service can trigger a fresh validation.
    $leaf = [IO.Path]::GetFileName($path)
    $missing = $failure.CategoryInfo.Category -eq 'ObjectNotFound' -or
        $failure.Exception.GetBaseException() -is [IO.FileNotFoundException]
    if ($missing -and [IO.Path]::GetDirectoryName($path) -eq $Folder -and
        ($leaf -in @('status.json', 'control.json') -or $leaf -like '.write-*') -and
        -not (Test-Path -LiteralPath $path -ErrorAction Stop)) {
        throw [IO.FileNotFoundException]::new($reason, $path)
    }
    Refuse-Access $path $me $reason
}
function Test-StateEntry($path, $ancestor) {
    try { $item = Get-Item -LiteralPath $path -Force }
    catch { Stop-Inspection $path 'cannot inspect entry' $_ }
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        Refuse-Access $path $me 'reparse point'
    }
    # Windows PowerShell may inherit a module path from another shell.
    # Read the descriptor directly without relying on command auto-loading.
    try {
        $acl = if ($item.PSIsContainer) {
            [IO.Directory]::GetAccessControl($path)
        } else {
            [IO.File]::GetAccessControl($path)
        }
    }
    catch { Stop-Inspection $path 'cannot read permissions' $_ }
    $raw = [System.Security.AccessControl.RawSecurityDescriptor]::new($acl.GetSecurityDescriptorBinaryForm(), 0)
    Test-StatePermissions $path $raw $ancestor
    if (-not $item.PSIsContainer) { return }
    try { $checkout = Test-Path -LiteralPath (Join-Path $path '.git') }
    catch { Refuse-Access $path $me 'cannot inspect directory' }
    if ($checkout) {
        Refuse-Access $path $me 'do not use a checkout for state'
    }
}
$parent = [IO.Directory]::GetParent($Folder)
$chain = @()
while ($null -ne $parent) {
    $chain = @($parent.FullName) + $chain
    $parent = $parent.Parent
}
for ($attempt = 0; $attempt -lt 4; $attempt++) {
    try {
        foreach ($above in $chain) { Test-StateEntry $above $true }
        if ($Create -and -not (Test-Path -LiteralPath $Folder)) {
            $acl = [System.Security.AccessControl.DirectorySecurity]::new()
            $acl.SetAccessRuleProtection($true, $false)
            foreach ($sid in @($me, $system, $admins)) {
                $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
                    $sid, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
            }
            try { [void][IO.Directory]::CreateDirectory($Folder, $acl) }
            catch { Refuse-Access $Folder $me 'cannot create private directory' }
        }
        Test-StateEntry $Folder $false
        try { $entries = Get-ChildItem -LiteralPath $Folder -Force }
        catch { Refuse-Access $Folder $me 'cannot enumerate directory' }
        foreach ($item in $entries) {
            Test-StateEntry $item.FullName $false
        }
        break
    } catch [IO.FileNotFoundException] {
        if ($attempt -eq 3) { Refuse-Access $_.Exception.FileName $me 'entry changed during inspection' }
        Start-Sleep -Milliseconds 25
    }
}
