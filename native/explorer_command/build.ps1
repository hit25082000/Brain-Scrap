$ErrorActionPreference = 'Stop'
$projectRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$outputDir = Join-Path $PSScriptRoot 'bin'
$outputDll = Join-Path $outputDir 'BrainScrapContextMenu.dll'
$outputObj = Join-Path $outputDir 'BrainScrapContextMenu.obj'
$definitionFile = Join-Path $PSScriptRoot 'BrainScrapContextMenu.def'
$vsRoot = 'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC\14.44.35207\bin\Hostx64\x64'
$sdkRoot = 'C:\Program Files (x86)\Windows Kits\10\Include\10.0.26100.0'
$sdkLib = 'C:\Program Files (x86)\Windows Kits\10\Lib\10.0.26100.0'
$vcInclude = 'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC\14.44.35207\include'
$vcLib = 'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools\VC\Tools\MSVC\14.44.35207\lib\x64'
$cl = Join-Path $vsRoot 'cl.exe'
$link = Join-Path $vsRoot 'link.exe'
if (!(Test-Path $cl) -or !(Test-Path $link)) { throw 'VS 2022 x64 compiler/linker were not found.' }
New-Item -ItemType Directory -Force -Path $outputDir | Out-Null
$env:PATH = "$vsRoot;$env:PATH"
$env:LIB = "$(Join-Path $sdkLib 'um\x64');$(Join-Path $sdkLib 'ucrt\x64');$vcLib"
$includes = @('/I', $vcInclude, '/I', (Join-Path $sdkRoot 'um'), '/I', (Join-Path $sdkRoot 'shared'), '/I', (Join-Path $sdkRoot 'ucrt'))
$libs = @('/LIBPATH:' + (Join-Path $sdkLib 'um\x64'), '/LIBPATH:' + (Join-Path $sdkLib 'ucrt\x64'))
& $cl /nologo /c /std:c++17 /EHsc /MT /O2 /W4 /DUNICODE /D_UNICODE @includes (Join-Path $PSScriptRoot 'BrainScrapContextMenu.cpp') "/Fo$outputObj"
if ($LASTEXITCODE -ne 0) { throw "cl.exe failed with exit code $LASTEXITCODE" }
& $link /nologo /DLL /MACHINE:X64 "/OUT:$outputDll" "/DEF:$definitionFile" $outputObj @libs ole32.lib shell32.lib shlwapi.lib advapi32.lib uuid.lib
if ($LASTEXITCODE -ne 0) { throw "link.exe failed with exit code $LASTEXITCODE" }
Write-Output $outputDll
