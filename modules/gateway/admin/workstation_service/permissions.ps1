$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$system = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-18')
$admins = [System.Security.Principal.SecurityIdentifier]::new('S-1-5-32-544')
$trustedInstallerSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
$trusted = @($me.Value, $system.Value, $admins.Value)
function Refuse-Access($path, $sid, $right) {
    $account = $sid.Value
    try { $account = $sid.Translate([System.Security.Principal.NTAccount]).Value }
    catch [System.Security.Principal.IdentityNotMappedException] { $account = $sid.Value }
    throw [IO.InvalidDataException]::new("$path - $account - $right")
}
function Test-StatePermissions($path, $raw, $ancestor) {
    $owner = $raw.Owner
    # Windows may assign the drive root to TrustedInstaller. This exception is ownership only.
    if ($owner.Value -notin $trusted -and -not ($ancestor -and $owner.Value -eq $trustedInstallerSid)) {
        Refuse-Access $path $owner 'owner'
    }
    if ($null -eq $raw.DiscretionaryAcl) { Refuse-Access $path $owner 'unrestricted access' }
    foreach ($ace in $raw.DiscretionaryAcl) {
        if ($ace.AceQualifier -eq 'AccessDenied') { continue }
        if ($ace.AceQualifier -ne 'AccessAllowed') { Refuse-Access $path $owner 'unsupported ACL entry' }
        if ($ace.SecurityIdentifier.Value -in $trusted) { continue }
        if ($ancestor) {
            if ([int]$ace.AceFlags -band [int][System.Security.AccessControl.AceFlags]::InheritOnly) { continue }
            # Delete child, delete, write DACL, take ownership or generic write/full control.
            if (-not ($ace.AccessMask -band 0x500d0040)) { continue }
        }
        Refuse-Access $path $ace.SecurityIdentifier ([System.Security.AccessControl.FileSystemRights]$ace.AccessMask)
    }
}
