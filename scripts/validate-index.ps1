[CmdletBinding()]
param(
  [string]$IndexPath = (Join-Path $PSScriptRoot "..\index.json"),
  [switch]$Strict
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-ArrayLike {
  param([object]$Value)
  return $null -ne $Value -and $Value -is [System.Collections.IEnumerable] -and $Value -isnot [string]
}

function Test-HasProperty {
  param([object]$Object, [string]$Name)
  return $null -ne $Object -and $Object.PSObject.Properties.Name -contains $Name
}

function Get-OptionalStringProperty {
  param([object]$Object, [string]$Name)

  if (Test-HasProperty -Object $Object -Name $Name) {
    return [string]$Object.$Name
  }
  return ""
}

$artifactArches = @("windows-x64", "windows-arm64")
$artifactTypes = @("exe", "zip", "tar.gz", "tgz", "tar.xz")

# What keeps an artifact from being installable; empty when it is complete.
function Get-ArtifactMetadataProblems {
  param([object]$Artifact)

  $problems = New-Object System.Collections.Generic.List[string]
  if ($null -eq $Artifact -or $Artifact -is [string] -or $Artifact -is [ValueType]) {
    $problems.Add("not an object")
    return ,$problems
  }

  $type = Get-OptionalStringProperty -Object $Artifact -Name "type"
  if ($artifactTypes -cnotcontains $type) { $problems.Add("type '$type' is not one of $($artifactTypes -join ', ')") }
  if ((Get-OptionalStringProperty -Object $Artifact -Name "sha256") -cnotmatch "^[0-9a-f]{64}$") {
    $problems.Add("sha256 is not 64 lower-case hex digits")
  }
  # Measured from the published asset (AGENTS.md), so it is never optional.
  if ((Get-OptionalStringProperty -Object $Artifact -Name "size") -notmatch "^\d+$") { $problems.Add("size is missing or not a byte count") }
  if ((Test-HasProperty -Object $Artifact -Name "size_bytes") -and [string]$Artifact.size_bytes -notmatch "^\d+$") {
    $problems.Add("size_bytes is not a byte count")
  }

  $urls = @()
  if (Test-HasProperty -Object $Artifact -Name "urls") { $urls = $Artifact.urls }
  if (-not (Test-ArrayLike $urls) -or @($urls).Count -eq 0) {
    $problems.Add("urls is missing or empty")
  } else {
    foreach ($url in @($urls)) {
      if ([string]$url -notmatch "^https://") { $problems.Add("url '$url' is not https") }
    }
  }

  $files = @()
  if (Test-HasProperty -Object $Artifact -Name "files") { $files = $Artifact.files }
  if (-not (Test-ArrayLike $files) -or @($files).Count -eq 0) {
    $problems.Add("files is missing or empty")
  } else {
    foreach ($mapping in @($files)) {
      if (-not (Get-OptionalStringProperty -Object $mapping -Name "from") -or -not (Get-OptionalStringProperty -Object $mapping -Name "to")) {
        $problems.Add("a files entry lacks an explicit from/to")
        break
      }
    }
  }

  $layout = Get-OptionalStringProperty -Object $Artifact -Name "layout"
  if ((Test-HasProperty -Object $Artifact -Name "layout") -and @("flat", "shim") -cnotcontains $layout) {
    # wpm installs every value other than exactly "shim" as flat, silently.
    $problems.Add("layout '$layout' is neither 'flat' nor 'shim'")
  }
  return ,$problems
}

# ---------------------------------------------------------------------------
# File-mapping model. Every function below mirrors how wpm resolves a `files`
# entry (WinuxCmd src/commands/wpm.cpp: mapping_is_directory,
# mapping_default_to, artifact_destination_for_mapping, copy_artifact_files,
# payload_source_for, shim_payload_for), so a shape is judged the way the
# client will actually install it.
# ---------------------------------------------------------------------------

# mapping_is_directory: an explicit "kind", or a trailing separator on either
# side of the mapping.
function Test-MappingIsDirectory {
  param([object]$Mapping)

  $kind = (Get-OptionalStringProperty -Object $Mapping -Name "kind").ToLowerInvariant()
  if ($kind -eq "dir" -or $kind -eq "directory") { return $true }
  if ((Get-OptionalStringProperty -Object $Mapping -Name "from") -match "[\\/]$") { return $true }
  if ((Test-HasProperty -Object $Mapping -Name "to") -and $Mapping.to -is [string] -and $Mapping.to -match "[\\/]$") { return $true }
  return $false
}

# The comparison form of a relative path: forward slashes, lower case (Win32
# names are case-insensitive), no empty or "." segments, no trailing
# separator. "" is the base directory itself (the payload root for shim
# layouts, the installation root for flat ones).
function Get-NormalizedRelPath {
  param([string]$Path)

  $segments = @(foreach ($segment in ($Path -split "[\\/]")) {
    if ($segment -ne "" -and $segment -ne ".") { $segment }
  })
  return (($segments -join "/").ToLowerInvariant())
}

function Get-RelParent {
  param([string]$Path)

  $slash = $Path.LastIndexOf("/")
  if ($slash -lt 0) { return "" }
  return $Path.Substring(0, $slash)
}

function Get-RelLeaf {
  param([string]$Path)
  return $Path.Substring($Path.LastIndexOf("/") + 1)
}

function Join-RelPath {
  param([string]$Base, [string]$Rest)

  if ($Base -eq "") { return $Rest }
  if ($Rest -eq "") { return $Base }
  return "$Base/$Rest"
}

# True when $Child is $Parent itself or lies below it.
function Test-RelPathInside {
  param([string]$Child, [string]$Parent)

  if ($Parent -eq "") { return $true }
  return $Child -eq $Parent -or $Child.StartsWith($Parent + "/", [System.StringComparison]::Ordinal)
}

# $Child's path relative to $Parent (which must contain it).
function Get-RelPathBelow {
  param([string]$Child, [string]$Parent)

  if ($Parent -eq "") { return $Child }
  if ($Child -eq $Parent) { return "" }
  return $Child.Substring($Parent.Length + 1)
}

# Why a mapping path would escape the extraction directory or the payload /
# installation root; "" when it stays inside. A leading separator is harmless
# only in a flat `to` (normalized_package_target strips it); a shim `to` or a
# `from` joined onto a rooted path replaces everything but the drive.
function Get-PathEscape {
  param([string]$Path, [bool]$LeadingSeparatorStripped)

  if ($Path -match "^[A-Za-z]:") { return "is drive-qualified" }
  if (-not $LeadingSeparatorStripped -and $Path -match "^[\\/]") { return "is rooted" }
  if (@($Path -split "[\\/]") -contains "..") { return "climbs out with '..'" }
  return ""
}

# One record per `files` entry, in install order, with the destination wpm
# derives for it: relative to opt/<pkg>/ for layout: shim, relative to the
# installation root for flat (where a bare file name means usr/bin/<name>).
function Get-ArtifactMappings {
  param([object]$Artifact, [string]$Layout)

  $mappings = New-Object System.Collections.Generic.List[object]
  if (-not (Test-HasProperty -Object $Artifact -Name "files") -or -not (Test-ArrayLike $Artifact.files)) { return ,$mappings }

  $position = 0
  foreach ($mapping in @($Artifact.files)) {
    $position += 1
    $from = Get-OptionalStringProperty -Object $mapping -Name "from"
    if ($from -eq "") { continue }
    $isDirectory = Test-MappingIsDirectory -Mapping $mapping
    if ((Test-HasProperty -Object $mapping -Name "to") -and $mapping.to -is [string] -and $mapping.to -ne "") {
      $to = [string]$mapping.to
    } else {
      # mapping_default_to: the final segment of the (trimmed) `from`.
      $trimmed = $from
      if ($isDirectory) { $trimmed = $from.TrimEnd('\', '/') }
      $to = @($trimmed -split "[\\/]")[-1]
    }

    $destination = Get-NormalizedRelPath -Path $to
    if ($Layout -eq "flat") {
      $target = $to.Replace('\', '/').TrimStart('/')
      if (-not $isDirectory -and -not $target.Contains("/")) {
        $destination = Get-NormalizedRelPath -Path ("usr/bin/" + $target)
      }
    }

    $mappings.Add([pscustomobject]@{
      Position    = $position
      From        = $from
      To          = $to
      IsDirectory = $isDirectory
      Source      = Get-NormalizedRelPath -Path $from
      Destination = $destination
    })
  }
  return ,$mappings
}

function Format-Mapping {
  param([object]$Mapping)
  return "'$($Mapping.From)' -> '$($Mapping.To)'"
}

# Directories wpm creates in every root (ensure_install_layout) plus the root
# itself: a flat directory mapping onto one of them always finds its
# destination present.
$alwaysPresentFlatDirectories = @("", "bin", "usr", "usr/bin", "usr/local", "usr/local/bin", "etc", "var", "dev", "opt")

# Tokens that name an x64 build inside an archive path.
$x64PathToken = "(?<![a-z0-9])(x64|win64|amd64|x86_64|x86-64)(?![a-z0-9])"

function Test-ArtifactFileMappings {
  param(
    [string]$Package,
    [string]$Arch,
    [object]$Artifact,
    [System.Collections.Generic.List[string]]$Errors,
    [System.Collections.Generic.List[string]]$Warnings
  )

  $label = "$Package [$Arch]"
  $layout = Get-OptionalStringProperty -Object $Artifact -Name "layout"
  if ($layout -cne "shim") { $layout = "flat" }
  $base = if ($layout -eq "shim") { "opt/$Package/" } else { "<root>/" }
  # The List itself: wrapping the call in @() would yield a one-element
  # array holding the List.
  $mappings = Get-ArtifactMappings -Artifact $Artifact -Layout $layout

  foreach ($mapping in $mappings) {
    $escape = Get-PathEscape -Path $mapping.From -LeadingSeparatorStripped $false
    if ($escape) { $Errors.Add("$label 'from' path '$($mapping.From)' $escape; it must stay inside the extracted artifact.") }
    $escape = Get-PathEscape -Path $mapping.To -LeadingSeparatorStripped ($layout -eq "flat")
    if ($escape) { $Errors.Add("$label 'to' path '$($mapping.To)' $escape; it must stay inside $base.") }
  }

  # Install order (copy_artifact_files). A directory mapping stops with
  # "destination exists; use --force" when its destination is already there,
  # and every earlier mapping that lands inside it has just created it - so
  # the overlap fails on every fresh install, whatever the payload contains.
  for ($later = 0; $later -lt $mappings.Count; $later++) {
    if (-not $mappings[$later].IsDirectory) { continue }
    for ($earlier = 0; $earlier -lt $later; $earlier++) {
      if (Test-RelPathInside -Child $mappings[$earlier].Destination -Parent $mappings[$later].Destination) {
        $Errors.Add("$label $(Format-Mapping $mappings[$earlier]) is installed before the directory mapping $(Format-Mapping $mappings[$later]) and lands inside its destination: it creates that directory first, so the directory mapping then stops with 'destination exists; use --force' on every fresh install. Put the directory mapping first, or map the file outside it.")
      }
    }
  }

  foreach ($file in $mappings) {
    if ($file.IsDirectory) { continue }
    foreach ($directory in $mappings) {
      if (-not $directory.IsDirectory) { continue }
      if ($file.Destination -eq $directory.Destination -and $directory.Position -lt $file.Position) {
        $Errors.Add("$label $(Format-Mapping $file) installs a file onto the directory that $(Format-Mapping $directory) creates.")
        continue
      }
      if ($directory.Position -gt $file.Position) { continue }
      if ($file.Source -eq $directory.Source -or -not (Test-RelPathInside -Child $file.Source -Parent $directory.Source)) { continue }
      # payload_source_for: a file the directory mapping already installed is
      # re-linked from that installed copy. Mapped onto that same path, the
      # copy is both source and destination: wpm unlinks it, then cannot link
      # it back, and the install fails.
      $treePosition = Join-RelPath -Base $directory.Destination -Rest (Get-RelPathBelow -Child $file.Source -Parent $directory.Source)
      if ($treePosition -eq $file.Destination) {
        $Errors.Add("$label $(Format-Mapping $file) maps a file onto the path where $(Format-Mapping $directory) already installs it: wpm sources it from that installed copy, unlinks the destination - the source itself - and the install fails. Drop the file mapping; the directory mapping already ships the file.")
      }
    }
  }

  $byDestination = @{}
  foreach ($file in $mappings) {
    if ($file.IsDirectory) { continue }
    if ($byDestination.ContainsKey($file.Destination)) {
      $first = $byDestination[$file.Destination]
      if ($first.Source -ne $file.Source) {
        $Errors.Add("$label $(Format-Mapping $first) and $(Format-Mapping $file) both install $base$($file.Destination); the second stops with 'destination exists; use --force'.")
      }
      continue
    }
    $byDestination[$file.Destination] = $file
  }

  foreach ($file in $mappings) {
    if ($file.IsDirectory -or $file.Source -notmatch "\.dll$") { continue }
    if ((Get-RelLeaf -Path $file.Source) -ne (Get-RelLeaf -Path $file.Destination)) {
      $Errors.Add("$label $(Format-Mapping $file) renames a DLL: the loader resolves imports by file name, so whatever imports '$(Get-RelLeaf -Path $file.Source)' no longer finds it. Keep the DLL's file name.")
    }
  }

  if ($layout -eq "flat") {
    foreach ($directory in $mappings) {
      if ($directory.IsDirectory -and $alwaysPresentFlatDirectories -contains $directory.Destination) {
        $Errors.Add("$label the flat directory mapping $(Format-Mapping $directory) targets <root>/$($directory.Destination), a directory wpm creates in every root: the install always stops ('destinations exist but are not wpm-managed' / 'destination exists; use --force'), and --force spills the tree into a shared directory. Use layout: shim, or map the tree to opt/$Package/.")
      }
    }
  }

  if ($layout -eq "shim") {
    # wpm-source#72. A shim payload runs from wherever its mapping puts it
    # and finds its DLLs and RUNTIME_PREFIX-style paths (git's exec-path and
    # templates, rustc's sysroot, cmake's share/) relative to that spot. wpm
    # forwards <cmd> to opt/<pkg>/<cmd>.exe first, then to a file mapping
    # whose destination is <cmd>.exe, and only then searches the
    # directory-mapped trees (shim_payload_for) - so an exe copied out of
    # its tree wins over the in-tree original and runs detached from it.
    # Whether a given exe survives that (a static cargo.exe does, rustc.exe
    # dies 0xC0000135) is invisible from the index, so the shape itself is
    # rejected. A copy beside its tree position (vim.exe -> vi.exe in the
    # same directory) shares that position's DLLs and prefix and is fine.
    foreach ($file in $mappings) {
      if ($file.IsDirectory -or $file.Source -notmatch "\.exe$") { continue }
      $treePositions = @(foreach ($directory in $mappings) {
        if (-not $directory.IsDirectory -or $file.Source -eq $directory.Source) { continue }
        if (-not (Test-RelPathInside -Child $file.Source -Parent $directory.Source)) { continue }
        [pscustomobject]@{
          Mapping  = $directory
          Position = Join-RelPath -Base $directory.Destination -Rest (Get-RelPathBelow -Child $file.Source -Parent $directory.Source)
        }
      })
      if ($treePositions.Count -eq 0) { continue }
      $fileDirectory = Get-RelParent -Path $file.Destination
      if (@($treePositions | Where-Object { (Get-RelParent -Path $_.Position) -eq $fileDirectory }).Count -gt 0) { continue }
      $tree = $treePositions[0]
      $Errors.Add("$label $(Format-Mapping $file) copies an executable out of the tree that $(Format-Mapping $tree.Mapping) installs it in (opt/$Package/$($tree.Position)): shims forward to the copy at opt/$Package/$($file.Destination), detached from the DLLs and runtime files beside its tree position - STATUS_DLL_NOT_FOUND (0xC0000135) for DLL-bound payloads, a wrong RUNTIME_PREFIX for self-locating ones (wpm-source#72). Drop the copy: wpm finds the exe inside the mapped tree.")
    }

    # The enumerated form of the same split: an exe and a DLL that ship side
    # by side, mapped into different directories.
    foreach ($exe in $mappings) {
      if ($exe.IsDirectory -or $exe.Source -notmatch "\.exe$") { continue }
      $stranded = @(foreach ($dll in $mappings) {
        if ($dll.IsDirectory -or $dll.Source -notmatch "\.dll$") { continue }
        if ((Get-RelParent -Path $dll.Source) -ne (Get-RelParent -Path $exe.Source)) { continue }
        if ((Get-RelParent -Path $dll.Destination) -eq (Get-RelParent -Path $exe.Destination)) { continue }
        $dll.From
      })
      if ($stranded.Count -gt 0) {
        $Errors.Add("$label $(Format-Mapping $exe) is installed apart from $($stranded -join ', '), which ship$(if ($stranded.Count -eq 1) { 's' }) beside it: the loader looks for DLLs in the exe's own directory, so a payload that imports them dies with STATUS_DLL_NOT_FOUND, 0xC0000135 (wpm-source#72). Keep the exe and its DLLs in one directory.")
      }
    }
  }

  $urls = @()
  if ((Test-HasProperty -Object $Artifact -Name "urls") -and (Test-ArrayLike $Artifact.urls)) { $urls = @($Artifact.urls | ForEach-Object { ([string]$_).ToLowerInvariant() }) }
  foreach ($url in $urls) {
    if ($url -match "/releases/latest/download/") {
      $Warnings.Add("$label downloads from a moving URL ($url): it serves whatever the newest upstream release ships, so the sha256 pin breaks on the next release - or already has. Pin the release tag.")
    }
  }

  # arm64 entries copied from their x64 sibling. find_artifact_path falls
  # back to a search by the final path segment, which still finds
  # 'x64-dir/tool.exe' as 'arm64-dir/tool.exe' - but not a leaf that itself
  # names the x64 build ('tool-x64/' as a directory, 'tool_amd64.exe' as a
  # file): that install fails with 'extracted path not found'. A single-file
  # `exe` artifact is found whatever its `from` says.
  if ($Arch -eq "windows-arm64" -and (Get-OptionalStringProperty -Object $Artifact -Name "type") -ne "exe" -and $urls.Count -gt 0) {
    $x64Named = @(foreach ($mapping in $mappings) {
      $match = [regex]::Match((Get-RelLeaf -Path $mapping.Source), $x64PathToken)
      if ($match.Success -and $urls[0] -notmatch ("(?<![a-z0-9])" + [regex]::Escape($match.Value) + "(?![a-z0-9])")) { $mapping.From }
    })
    if ($x64Named.Count -gt 0) {
      $Warnings.Add("$label maps $($x64Named -join ', '), named for an x64 build the arm64 archive is unlikely to contain: wpm's by-name fallback cannot find it either, so the install would fail with 'extracted path not found'. Use the arm64 archive's own paths.")
    }
  }
}

# Only ecosystem package managers that install other software stay banned.
# Relocatable, sha256-pinned toolchains are admitted under the `toolchain`
# category (see README "Toolchain tier").
$outOfScopeCommands = @(
  "winget", "scoop", "choco", "chocolatey"
)

function Test-OutOfScopePackage {
  param([object]$Package)

  $packageName = ([string]$Package.name).ToLowerInvariant()
  if ($outOfScopeCommands -contains $packageName) { return $true }

  $packageCommands = @()
  if (Test-HasProperty -Object $Package -Name "commands") { $packageCommands = @($Package.commands) }
  if ($packageCommands.Count -gt 0) {
    foreach ($command in $packageCommands) {
      if ($outOfScopeCommands -contains ([string]$command).ToLowerInvariant()) {
        return $true
      }
    }
  }

  $category = (Get-OptionalStringProperty -Object $Package -Name "category").ToLowerInvariant()
  return @("package-manager") -contains $category
}

$resolvedIndexPath = (Resolve-Path -LiteralPath $IndexPath).Path
$index = Get-Content -Raw -LiteralPath $resolvedIndexPath | ConvertFrom-Json

$errors = New-Object System.Collections.Generic.List[string]
$warnings = New-Object System.Collections.Generic.List[string]
if (-not (Get-OptionalStringProperty -Object $index -Name "schema")) { $errors.Add("Missing top-level schema.") }
if (-not (Get-OptionalStringProperty -Object $index -Name "name")) { $errors.Add("Missing top-level name.") }
if (-not (Test-HasProperty -Object $index -Name "packages") -or -not (Test-ArrayLike $index.packages)) { $errors.Add("Missing top-level packages array.") }

$packages = @()
if (Test-HasProperty -Object $index -Name "packages") { $packages = @($index.packages) }
$names = @{}
$installable = 0
$indexOnly = 0

foreach ($pkg in $packages) {
  $name = Get-OptionalStringProperty -Object $pkg -Name "name"
  if (-not $name) {
    $errors.Add("Package entry missing name.")
    continue
  }

  if ($names.ContainsKey($name)) {
    $errors.Add("Duplicate package name: $name")
  }
  $names[$name] = $pkg

  if (Test-OutOfScopePackage -Package $pkg) {
    $errors.Add("$name is out of scope for WPM; ecosystem package managers that install other software are not admitted.")
  }

  foreach ($field in @("description", "kind", "license")) {
    if (-not (Get-OptionalStringProperty -Object $pkg -Name $field)) {
      $errors.Add("$name missing $field.")
    }
  }
  $packageCategory = (Get-OptionalStringProperty -Object $pkg -Name "category").ToLowerInvariant()
  $commandList = @()
  if (Test-HasProperty -Object $pkg -Name "commands") { $commandList = @($pkg.commands) }
  # bundle entries install nothing of their own - their members carry the
  # commands - so like i18n they are exempt from the commands requirement.
  if ($packageCategory -ne "i18n" -and (Get-OptionalStringProperty -Object $pkg -Name "kind") -ne "bundle" -and $commandList.Count -eq 0) {
    $errors.Add("$name missing commands.")
  }

  if (Test-HasProperty -Object $pkg -Name "aliases") {
    if (-not (Test-ArrayLike $pkg.aliases)) {
      $errors.Add("$name aliases must be an array.")
    } else {
      foreach ($alias in @($pkg.aliases)) {
        $aliasName = [string]$alias
        if ($alias -isnot [string]) { $aliasName = Get-OptionalStringProperty -Object $alias -Name "name" }
        if (-not $aliasName) { $errors.Add("$name contains an alias without a name.") }
      }
    }
  }

  if (Test-HasProperty -Object $pkg -Name "layout") {
    $errors.Add("$name carries 'layout' at package level, where wpm never reads it; set it on each artifact.")
  }

  $artifactProps = @()
  # alias (git) and bundle (build-base) entries carry no artifacts; strict
  # mode raises on plain property access when the key is absent.
  if ((Test-HasProperty -Object $pkg -Name "artifacts") -and $pkg.artifacts) {
    $artifactProps = @($pkg.artifacts.PSObject.Properties)
  }

  if ($artifactProps.Count -eq 0) {
    $indexOnly += 1
    continue
  }

  $readyArtifacts = 0
  $layoutsByArch = [ordered]@{}
  foreach ($prop in $artifactProps) {
    if ($artifactArches -cnotcontains $prop.Name) {
      $errors.Add("$name has artifact key '$($prop.Name)'; wpm only resolves $($artifactArches -join ' / ').")
    }
    $problems = Get-ArtifactMetadataProblems -Artifact $prop.Value
    if ($problems.Count -eq 0) {
      $readyArtifacts += 1
    } else {
      $errors.Add("$name has incomplete artifact metadata for $($prop.Name): $($problems -join '; ').")
    }
    if ($prop.Value -is [string] -or $null -eq $prop.Value) { continue }

    $artifactLayout = Get-OptionalStringProperty -Object $prop.Value -Name "layout"
    if ($artifactLayout -cne "shim") { $artifactLayout = "flat" }
    $layoutsByArch[$prop.Name] = $artifactLayout
    Test-ArtifactFileMappings -Package $name -Arch $prop.Name -Artifact $prop.Value -Errors $errors -Warnings $warnings
  }

  if (@($layoutsByArch.Values | Sort-Object -Unique).Count -gt 1) {
    $warnings.Add("$name installs with different layouts per architecture ($(@($layoutsByArch.GetEnumerator() | ForEach-Object { "$($_.Key): $($_.Value)" }) -join ', ')); its commands then resolve differently on each, and the description can only be honest about one.")
  }

  if ($readyArtifacts -gt 0) {
    $installable += 1
  } else {
    $indexOnly += 1
  }
}

# An alias entry (`alias_of`) installs its target package by design, so it
# repeats (some of) the target's command names; that sharing is the point of
# the alias, not a conflict (git -> niugit). It must name a real package,
# though, and may only claim commands that package provides.
$aliasEntries = @{}
foreach ($pkg in $packages) {
  $pkgName = Get-OptionalStringProperty -Object $pkg -Name "name"
  $target = Get-OptionalStringProperty -Object $pkg -Name "alias_of"
  if (-not $pkgName -or -not $target) { continue }
  $aliasEntries[$pkgName] = $true
  if (-not $names.ContainsKey($target)) {
    $errors.Add("$pkgName is alias_of '$target', which the index does not contain.")
    continue
  }
  $targetPkg = $names[$target]
  if (Get-OptionalStringProperty -Object $targetPkg -Name "alias_of") {
    $errors.Add("$pkgName is alias_of '$target', which is itself an alias; point it at the package that installs something.")
  }
  $targetCommands = @()
  if (Test-HasProperty -Object $targetPkg -Name "commands") { $targetCommands = @($targetPkg.commands | ForEach-Object { ([string]$_).ToLowerInvariant() }) }
  if (Test-HasProperty -Object $pkg -Name "commands") {
    foreach ($command in @($pkg.commands)) {
      if ($targetCommands -notcontains ([string]$command).ToLowerInvariant()) {
        $errors.Add("$pkgName claims command '$command', which its alias target '$target' does not provide.")
      }
    }
  }
}

$commandOwners = @{}
foreach ($pkg in $packages) {
  $pkgName = Get-OptionalStringProperty -Object $pkg -Name "name"
  if ($aliasEntries.ContainsKey($pkgName)) { continue }
  if (Test-HasProperty -Object $pkg -Name "commands") {
    foreach ($command in @($pkg.commands)) {
      $commandName = ([string]$command).ToLowerInvariant()
      if (-not $commandName) { continue }
      if ($commandOwners.ContainsKey($commandName) -and $commandOwners[$commandName] -ne $pkgName) {
        $errors.Add("Command '$commandName' is provided by both '$($commandOwners[$commandName])' and '$pkgName'.")
      } else { $commandOwners[$commandName] = $pkgName }
    }
  }
  if (Test-HasProperty -Object $pkg -Name "aliases") {
    foreach ($alias in @($pkg.aliases)) {
      $aliasName = [string]$alias
      if ($alias -isnot [string]) { $aliasName = Get-OptionalStringProperty -Object $alias -Name "name" }
      $aliasName = $aliasName.ToLowerInvariant()
      if (-not $aliasName) { continue }
      if ($commandOwners.ContainsKey($aliasName) -and $commandOwners[$aliasName] -ne $pkgName) {
        $errors.Add("Alias '$aliasName' in '$pkgName' conflicts with '$($commandOwners[$aliasName])'.")
      } else { $commandOwners[$aliasName] = $pkgName }
    }
  }
}

# Flat payloads share <root>: two packages that map the same flat path (a
# runtime DLL in usr/bin, say) cannot both install - the second stops with
# 'destination exists; use --force'.
$flatOwners = @{}
foreach ($pkg in $packages) {
  $pkgName = Get-OptionalStringProperty -Object $pkg -Name "name"
  if (-not $pkgName -or -not (Test-HasProperty -Object $pkg -Name "artifacts") -or -not $pkg.artifacts) { continue }
  foreach ($prop in @($pkg.artifacts.PSObject.Properties)) {
    if ($prop.Value -is [string] -or $null -eq $prop.Value) { continue }
    if ((Get-OptionalStringProperty -Object $prop.Value -Name "layout") -ceq "shim") { continue }
    foreach ($mapping in (Get-ArtifactMappings -Artifact $prop.Value -Layout "flat")) {
      if ($mapping.IsDirectory) { continue }
      $key = "$($prop.Name)|$($mapping.Destination)"
      if ($flatOwners.ContainsKey($key) -and $flatOwners[$key] -ne $pkgName) {
        $errors.Add("'$($flatOwners[$key])' and '$pkgName' both install <root>/$($mapping.Destination) on $($prop.Name).")
      } else { $flatOwners[$key] = $pkgName }
    }
  }
}

Write-Host "Validated: $resolvedIndexPath"
Write-Host "Packages: $($packages.Count)"
Write-Host "Installable: $installable"
Write-Host "Index-only: $indexOnly"
Write-Host "Issues: $($errors.Count)"
Write-Host "Warnings: $($warnings.Count)"

foreach ($errorMessage in $errors) {
  Write-Host "ERROR: $errorMessage" -ForegroundColor Red
}
foreach ($warningMessage in $warnings) {
  Write-Host "WARN: $warningMessage" -ForegroundColor Yellow
}

if ($errors.Count -gt 0) {
  exit 1
}

if ($Strict -and ($indexOnly -gt 0 -or $warnings.Count -gt 0)) {
  Write-Host "ERROR: strict mode rejects index-only placeholders and warnings." -ForegroundColor Red
  exit 1
}
