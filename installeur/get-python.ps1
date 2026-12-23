# Installe un Python privé pour Memebot (dans le dossier de l'appli, sans toucher au reste du PC).
param([Parameter(Mandatory=$true)][string]$Dest)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$exe = Join-Path $Dest 'python.exe'
$pth = Join-Path $Dest 'python312._pth'

function Write-Pth {
    # Chemins vus par le Python de l'appli : ses dépendances + le code du bot.
    $lines = @('python312.zip', '.', 'Lib\site-packages', '..\app\lib', '..\app', 'import site')
    [IO.File]::WriteAllLines($pth, $lines)
}

if (Test-Path $exe) {
    Write-Output 'Python deja present, conserve.'
    Write-Pth
    exit 0
}

New-Item -ItemType Directory -Force -Path $Dest | Out-Null
$zip = Join-Path $env:TEMP ('memebot-python-' + [guid]::NewGuid().ToString() + '.zip')
$ok = $false
foreach ($v in @('3.12.10', '3.12.9', '3.12.8')) {
    $url = "https://www.python.org/ftp/python/$v/python-$v-embed-amd64.zip"
    try {
        Write-Output "Telechargement de Python $v depuis python.org..."
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
        $ok = $true
        break
    } catch {
        Write-Output "  echec : $($_.Exception.Message)"
    }
}
if (-not $ok) { Write-Output 'Impossible de telecharger Python (pas d internet ?).'; exit 2 }

Expand-Archive -Path $zip -DestinationPath $Dest -Force
Remove-Item $zip -Force -ErrorAction SilentlyContinue

# Vérifie que c'est bien le Python officiel (signature de la Python Software Foundation).
foreach ($f in @('python.exe', 'python312.dll')) {
    $sig = Get-AuthenticodeSignature (Join-Path $Dest $f)
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'Python Software Foundation') {
        Write-Output "Signature invalide sur $f : installation annulee."
        Remove-Item $Dest -Recurse -Force -ErrorAction SilentlyContinue
        exit 3
    }
}
Write-Pth
Write-Output 'Python installe.'
exit 0
