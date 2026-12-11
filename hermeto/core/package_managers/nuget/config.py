# SPDX-License-Identifier: GPL-3.0-only
from hermeto.core.models.output import EnvironmentVariable, ProjectFile
from hermeto.core.rooted_path import RootedPath

# NuGet reads a single config per directory, and nuget.config is the first name it tries, so the
# generated file takes precedence over (or, on case-insensitive file systems, replaces) any
# other casing of it.
# https://github.com/NuGet/NuGet.Client/blob/7a84dac70389380433c19c244f6c26fc2df55688/src/NuGet.Core/NuGet.Configuration/Settings/Settings.cs#L29-L37
NUGET_CONFIG_NAME = "nuget.config"

# <clear /> drops the values inherited from nuget.config files in parent directories and from
# the user-level config, so only the prefetched packages can be restored.
# https://learn.microsoft.com/en-us/nuget/reference/nuget-config-file
HERMETIC_NUGET_CONFIG = """\
<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <packageSources>
    <clear />
    <add key="hermeto" value="${output_dir}/deps/nuget/" />
  </packageSources>
  <fallbackPackageFolders>
    <clear />
  </fallbackPackageFolders>
  <packageSourceMapping>
    <clear />
    <packageSource key="hermeto">
      <package pattern="*" />
    </packageSource>
  </packageSourceMapping>
  <auditSources>
    <clear />
  </auditSources>
</configuration>
"""

# NuGet prefers packages in its global packages folder over package sources, point it to an empty
# directory. RestorePackagesPath is set too, because a project can set it to override NUGET_PACKAGES.
# https://learn.microsoft.com/en-us/nuget/consume-packages/managing-the-global-packages-and-cache-folders
GLOBAL_PACKAGES_FOLDER = "${output_dir}/deps/nuget/.global-packages/"


def hermetic_nuget_config(project_dir: RootedPath) -> ProjectFile:
    """Return a nuget.config that makes the project restore only the prefetched packages."""
    config_path = project_dir.join_within_root(NUGET_CONFIG_NAME)
    return ProjectFile(abspath=config_path.path, template=HERMETIC_NUGET_CONFIG)


def hermetic_environment() -> list[EnvironmentVariable]:
    """Return environment variables that make NuGet ignore packages of the build environment."""
    return [
        EnvironmentVariable(name="NUGET_PACKAGES", value=GLOBAL_PACKAGES_FOLDER),
        EnvironmentVariable(name="RestorePackagesPath", value=GLOBAL_PACKAGES_FOLDER),
        EnvironmentVariable(name="RestoreSources", value="${output_dir}/deps/nuget/"),
    ]
