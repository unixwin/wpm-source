# WPM 官方源数据结构

本文档描述 `index.json`(WPM 官方包索引)的结构,以及 `wpm` 命令 `--json` 输出的契约。可用于构建基于 JSON 的 GUI / TUI 前端。

## 1. index.json 顶层

```jsonc
{
  "schema": 1,                    // 索引 schema 版本(当前为 1)
  "name": "official",             // 源名称
  "version": "official-2026.08.20", // 源版本(日期后缀)
  "updated": "2026-08-20",        // 索引更新日期
  "sources": [ Source ... ],      // 该索引对应的上游镜像源
  "packages": [ Package ... ]     // 包列表
}
```

### Source

```jsonc
{
  "name": "official-github-raw",  // 源标识
  "region": "global",             // 适用区域: global | cn ...
  "priority": 10,                 // 数字越小优先级越高
  "description": "...",
  "homepage": "https://...",
  "index_urls": [ "https://..." ] // 该源可用的索引下载地址
}
```

### Package

```jsonc
{
  "name": "ripgrep",              // 包名(唯一,小写)
  "version": "15.2.0",            // 版本
  "description": "Fast recursive search tool.",
  "kind": "external",             // external | builtin | index-only ...
  "category": "search",           // 见下方 category 列表
  "license": "MIT OR Unlicense",  // SPDX 表达式
  "commands": [ "rg" ],           // 安装后暴露到 PATH 的命令名
  "artifacts": {                  // 按平台分组的安装包
    "windows-x64": Artifact,
    "windows-arm64": Artifact     // 可选
  }
}
```

已知 `category` 取值:`archive, backup, cloud, data, developer, document, editor, filesystem, i18n, interactive, media, navigation, network, search, security, shell, system, terminal, text, viewer`。

### Artifact

```jsonc
{
  "type": "zip",                  // exe | zip
  "sha256": "71b2fe...",          // 构件 SHA-256(十六进制小写)
  "urls": [ "https://..." ],      // 下载地址(可多个,顺序尝试)
  "files": [                      // 从压缩包到安装目录的文件映射
    { "from": "rg.exe", "to": "rg.exe" }
  ],
  "size": 1789611,                // 构件字节数(必填,从发布的构件实测)
  "layout": "shim"                // 可选:flat(默认)| shim
}
```

`files[].from` 是压缩包内相对路径,`files[].to` 是安装后的目标文件名(可省略路径)。多文件包(如 `sysinternals-suite` 含 151 个 exe、`qpdf` 含 qpdf.exe + VC 运行库 DLL)在此完整枚举。

### files 映射规则(`scripts/validate-index.ps1` 强制)

wpm 按 `files` 的数组顺序安装映射;validator 按同一语义(WinuxCmd `src/commands/wpm.cpp`)检查,以下形态直接报错。

**shim 载荷的 runtime-tree 规则(wpm-source#72)。** 载荷 exe 从映射把它放到的位置运行,并相对该位置解析私有 DLL 与 RUNTIME_PREFIX 类路径(git 的 exec-path/templates、rustc 的 sysroot `..\lib`、cmake 的 `..\share\cmake-X.Y`)。wpm 为 `<cmd>` 记录 `.wpm\shims.map` 时依次取:① `opt\<pkg>\<cmd>.exe`;② `to` 文件名为 `<cmd>.exe` 的文件映射目的;③ 目录映射树内递归找到的 `<cmd>.exe`。因此:

- 不要把 exe 从目录映射的树里复制到别的目录(如 `{"from":"bin/rustc.exe","to":"rustc.exe"}` 配 `{"from":"bin/","to":"bin/"}`):①/② 优先命中这个脱离了同级 DLL 与运行时树的副本,依赖 DLL 的载荷直接 `0xC0000135`(STATUS_DLL_NOT_FOUND),自定位的载荷前缀错位——MinGit `git` 与 rust 1.98.1 都栽在这里。直接映射整棵树,由 ③ 在树内找到 exe;在同一目录另存一份(`vim.exe` → `vi.exe`)不受影响。
- 逐文件枚举时,exe 与同目录出厂的 DLL 必须落在同一目录;DLL 不得改名(加载器按文件名解析导入)。

**客户端限制(WinuxCmd ≤ 1.2.4,索引无法绕开)。** PATH 入口 `<root>\bin\<cmd>.exe` 只有在载荷同目录带 DLL、或命令有 argv 适配时才指向转发器;否则它就是载荷本身的硬链接,从 PATH 运行时 exe 的目录是 `<root>\bin`,同样脱离了运行时树:`go` 报 `cannot find GOROOT directory`,shim 化的 cmake 报 `Could not find CMAKE_ROOT`(经 `usr\bin` 的转发器运行则正常)。整树、按自身路径定位资源、同目录又没有 DLL 的载荷,要等 wpm 让这类入口链接走转发器才能真正可用。

**安装顺序与重叠。** 目录映射在目的已存在时(未加 `--force`)直接失败,所以:

- 排在目录映射之前、却落入其目的的映射会先把该目录建出来,随后的目录映射必然失败——目录映射放在前面;
- 文件映射不得指向目录映射已经装到的同一路径:wpm 以那份已安装副本为源,删目的就删掉了源,安装失败;
- `flat` 的目录映射不得指向安装根或 wpm 为每个根都会创建的目录(`./`、`bin/`、`usr/bin/`、`etc/`、`opt/` 等):目的永远存在,安装永远被 `destinations exist but are not wpm-managed` 拦下,`--force` 则把整棵树倒进共享目录。整树一律用 `layout: shim`。

**迁移。** 改动已发布条目的映射或布局时,版本必须加修订号(`1.98.1-unixwin1`),`wpm outdated` 才会提示;用户执行 `wpm install <pkg> --force` 即可迁移——wpm 按旧回执删除新映射不再覆盖的文件(例如吊到包根的副本),并重写 `shims.map`。

### layout 字段

- `flat`(默认):所有映射文件直接装入 `usr\bin\`,适用于单 exe 包。
- `shim`:载荷(exe + 私有 DLL)自包含安装到 `<root>\opt\<pkg>\`;`usr\bin\<cmd>.exe` 是 winuxcmd.exe 自身的硬链接,运行时由分发器转发到 `opt\<pkg>\<cmd>.exe`。DLL 与真 exe 同目录,天然解析、无跨包冲突;卸载即删目录。适用于带 DLL 或多文件的包(ncat/qpdf/gawk/curl/xz/bzip2/sysinternals-suite)。

## 2. wpm --json 输出契约

`--json` 输出为纯 JSON(机器可读),不混入人类可读文本。

**版本化**:每个 `--json` 载荷顶层带 `"schema": 1`(整数)。字段只增不改;语义不兼容时递增,前端应校验该字段。

### wpm list --json / wpm search <q> --json

```jsonc
{
  "schema": 1,           // 契约版本
  "all": false,          // 是否列出全部(含 index-only)
  "category": "",        // 按 category 过滤时的值
  "hidden": 2,           // 被隐藏(如 index-only)的包数量
  "matched": 104,        // 本次命中的包数量
  "packages": [ ... ]    // 摘要包列表,见下方「摘要包」
}
```

每项为「摘要包」:

```jsonc
{
  "name": "winuxcmd",
  "version": "0.16.6",
  "description": "WinuxCmd core command set",
  "kind": "external",
  "category": "i18n",
  "license": "MIT",
  "commands": [ "winuxcmd", "wpm" ],
  "installed": true,           // 本机是否已安装
  "install_state": "ready",    // ready | ...(安装相关状态)
  "state": "ready",            // 包状态
  "artifact": {                // 摘要构件信息(非完整 Artifact)
    "arch": "windows-x64",
    "type": "zip",
    "layout": "flat",          // flat(默认)| shim(shim 包载荷在 opt\<pkg>\)
    "file_count": 1,
    "url_count": 1,
    "sha256_present": true,
    "size": 69357              // 仅当索引提供了 size 时存在
  }
}
```

### wpm installed --json

```jsonc
{
  "schema": 1,
  "matched": 12,         // 本 root 已安装的包数量
  "packages": [ ... ]    // 摘要包列表,结构同上(installed 恒为 true)
}
```

### wpm index status --json

```jsonc
{
  "schema": 1,
  "root": "C:\\winuxcmd",                     // WinuxCmd 根目录
  "local_index": "C:\\winuxcmd\\.wpm\\...",   // 本地索引文件路径
  "fallback": "builtin",                      // 索引缺失时的回退来源
  "version": "official-2026.08.20",           // 当前索引版本
  "updated": "2026-08-20",                    // 索引更新日期
  "packages": 123                             // 索引内包数量
}
```

### wpm links list --json

```jsonc
{
  "schema": 1,
  "bin": "C:\\winuxcmd\\usr\\bin",  // 命令入口目录(PATH 暴露点)
  "count": 2,
  "commands": [ "wpm", "winuxcmd" ] // 入口命令名(含 shim 转发器)
}
```

### wpm info <pkg> --json

返回完整 Package,并附加 `wpm` 包装字段:

```jsonc
{
  "schema": 1,
  // ...完整 Package 字段(name/version/description/kind/category/license/commands/artifacts)
  "wpm": {
    "name": "ripgrep",
    "version": "15.2.0",
    "description": "...",
    "kind": "external",
    "category": "search",
    "license": "MIT OR Unlicense",
    "commands": [ "rg" ],
    "installed": true,
    "install_state": "ready",
    "state": "ready",
    "artifact": {
      "arch": "windows-x64",
      "type": "zip",
      "file_count": 1,
      "url_count": 1,
      "sha256_present": true
    }
  }
}
```

## 3. 已知限制(供 TUI / GUI 前端参考)

- `wpm list --json`、`wpm search --json`、`wpm installed --json` 顶层返回 `schema`/`matched` 计数 + `packages` 摘要列表;`wpm info --json` 返回完整包 + `wpm` 运行期状态;`wpm index status --json` 与 `wpm links list --json` 覆盖索引与入口状态。
- 摘要包里的 `artifact` 不含 `files`/`urls` 完整内容;需要下载细节时请用 `wpm info`。
- 变更类子命令(`install`/`uninstall`/`update`)暂无 `--json`;前端应以退出码为准,进度文本仅作展示。

## 4. 校验与生成脚本

| 脚本 | 用途 |
|---|---|
| `scripts/validate-index.ps1` | 校验 index.json 结构、SHA 摘要格式、包与命令引用一致性,以及上文的 files 映射规则(runtime-tree、安装顺序与重叠、flat 根目录、DLL 改名、路径越界);输出 Packages / Installable / Index-only / Issues / Warnings。Warnings(各架构 layout 不一致、arm64 映射沿用 x64 文件名、`releases/latest` 浮动 URL)不阻断,`-Strict` 时与 index-only 一并视为失败 |
| `scripts/update-package.ps1` | 新增/更新单个包;自动计算 SHA256(下载)与 size(HEAD Content-Length);支持多文件映射 `-Files "from=to" ...` |
| `scripts/backfill-size.ps1` | 对缺失 `size` 的包通过 HEAD 请求回填字节数 |