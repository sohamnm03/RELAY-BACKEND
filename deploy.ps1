<#
.SYNOPSIS
    Validates and deploys this Flask app (wrapped as an Azure Function) to relay-backend.

.USAGE
    From the project root, in PowerShell:
        .\deploy.ps1

    First-time setup on a new machine:
        1. Install Azure CLI:            winget install -e --id Microsoft.AzureCLI
        2. Install Functions Core Tools: winget install -e --id Microsoft.Azure.FunctionsCoreTools
        3. Install Python 3.11:          winget install -e --id Python.Python.3.11
        4. Close and reopen the terminal so PATH updates take effect.
        5. Log in once:                  az login
#>

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$AppName = "relay-backend"
$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPath = Join-Path $ProjectRoot ".deploy-venv"

function Assert-LastCommandSucceeded {
    param([Parameter(Mandatory = $true)][string]$Message)

    if ($LASTEXITCODE -ne 0) {
        throw $Message
    }
}

Push-Location $ProjectRoot
try {
    Write-Host "== Deploying $AppName ==" -ForegroundColor Cyan

    # 1. Check Azure CLI is available and authenticated.
    if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
        Write-Host "Azure CLI not found. Install it with:" -ForegroundColor Red
        Write-Host "  winget install -e --id Microsoft.AzureCLI"
        exit 1
    }

    az account show --output none 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Not logged in to Azure. Running 'az login'..." -ForegroundColor Yellow
        az login
        Assert-LastCommandSucceeded "Azure login failed."
    }

    # 2. Check Azure Functions Core Tools is available.
    if (-not (Get-Command func -ErrorAction SilentlyContinue)) {
        Write-Host "Azure Functions Core Tools not found. Install it with:" -ForegroundColor Red
        Write-Host "  winget install -e --id Microsoft.Azure.FunctionsCoreTools"
        exit 1
    }

    # 3. Use Python 3.11, matching the Function App runtime documented by this project.
    $PythonCommand = Get-Command py -ErrorAction SilentlyContinue
    $PythonExecutable = if ($PythonCommand) { $PythonCommand.Source } else {
        $PythonCommand = Get-Command python -ErrorAction SilentlyContinue
        if (-not $PythonCommand) {
            Write-Host "Python not found. Install Python 3.11 with:" -ForegroundColor Red
            Write-Host "  winget install -e --id Python.Python.3.11"
            exit 1
        }
        $PythonCommand.Source
    }
    $PythonArguments = if ((Split-Path $PythonExecutable -Leaf) -eq "py.exe") { @("-3.11") } else { @() }

    & $PythonExecutable @PythonArguments -c "import sys; assert sys.version_info[:2] == (3, 11), f'Python 3.11 is required; found {sys.version.split()[0]}'"
    Assert-LastCommandSucceeded "Python 3.11 is required for this deployment."

    # 4. Build a clean virtual environment and validate the application before upload.
    if (Test-Path -LiteralPath $VenvPath) {
        Remove-Item -LiteralPath $VenvPath -Recurse -Force
    }

    Write-Host "Creating a temporary virtual environment..." -ForegroundColor Cyan
    & $PythonExecutable @PythonArguments -m venv $VenvPath
    Assert-LastCommandSucceeded "Failed to create the temporary virtual environment."

    $VenvPython = Join-Path $VenvPath "Scripts\python.exe"
    & $VenvPython -m pip install --upgrade pip -q
    Assert-LastCommandSucceeded "Failed to upgrade pip."
    & $VenvPython -m pip install -r requirements.txt -q
    Assert-LastCommandSucceeded "Failed to install requirements.txt."

    Write-Host "Validating the Azure Functions entry point..." -ForegroundColor Cyan
    & $VenvPython -c "import function_app; print('OK: function_app.py imports cleanly')"
    Assert-LastCommandSucceeded "Import validation failed. Fix the error above before deploying."

    Write-Host "Compiling Python files..." -ForegroundColor Cyan
    & $VenvPython -m py_compile app.py users.py function_app.py
    Assert-LastCommandSucceeded "Python compilation failed."

    # 5. Publish to the configured Azure Function App.
    Write-Host "Publishing to Azure..." -ForegroundColor Cyan
    func azure functionapp publish $AppName --python
    Assert-LastCommandSucceeded "Deployment failed. See the output above."

    Write-Host "== Deployment finished ==" -ForegroundColor Green
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
}
finally {
    if (Test-Path -LiteralPath $VenvPath) {
        Remove-Item -LiteralPath $VenvPath -Recurse -Force
    }
    Pop-Location
}

