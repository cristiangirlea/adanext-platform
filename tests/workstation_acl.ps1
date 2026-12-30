# Windows-only. Construct descriptors in memory. No account or file permissions are changed.
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot/../modules/gateway/admin/workstation_service/permissions.ps1"

function Assert-StatePolicy($sddl, $ancestor, $reason) {
    $descriptor = [System.Security.AccessControl.RawSecurityDescriptor]::new($sddl)
    try {
        Test-StatePermissions 'sample' $descriptor $ancestor
        if ($reason) { throw "expected a refusal for $reason" }
    } catch [IO.InvalidDataException] {
        if (-not $reason -or $_.Exception.Message -notmatch "^sample - .+ - .*$reason") {
            throw
        }
    }
}

Assert-StatePolicy 'O:SYD:(A;;FA;;;SY)(A;;FA;;;BA)' $false $null
$installer = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
Assert-StatePolicy "O:${installer}D:(A;;FA;;;SY)" $true $null
# State directories and their files both use the non-ancestor policy.
Assert-StatePolicy "O:${installer}D:(A;OICI;FA;;;SY)" $false 'owner'
Assert-StatePolicy "O:${installer}D:(A;;FA;;;SY)" $false 'owner'
Assert-StatePolicy "O:${installer}D:(A;;SD;;;WD)" $true 'Delete'
Assert-StatePolicy "O:SYD:(A;;FA;;;$installer)" $true 'FullControl'
Assert-StatePolicy "O:SYD:(A;;FR;;;$installer)" $false 'Read'
Assert-StatePolicy 'O:BAD:(A;;FR;;;WD)' $true $null
Assert-StatePolicy 'O:SYD:(A;OIIO;FA;;;WD)' $true $null
Assert-StatePolicy 'O:WDD:(A;;FR;;;SY)' $true 'owner'
Assert-StatePolicy 'O:WDD:(A;;FR;;;SY)' $false 'owner'
Assert-StatePolicy 'O:SY' $false 'unrestricted access'
Assert-StatePolicy 'O:SYD:(A;;FR;;;WD)' $false 'Read'
Assert-StatePolicy 'O:SYD:(A;OIIO;FA;;;WD)' $false 'FullControl'
Assert-StatePolicy 'O:SYD:(A;;0x40;;;WD)' $true 'DeleteSubdirectoriesAndFiles'
Assert-StatePolicy 'O:SYD:(A;;SD;;;WD)' $true 'Delete'
Assert-StatePolicy 'O:SYD:(A;;WD;;;WD)' $true 'ChangePermissions'
Assert-StatePolicy 'O:SYD:(A;;WO;;;WD)' $true 'TakeOwnership'
Write-Output 'ACL cases passed'
