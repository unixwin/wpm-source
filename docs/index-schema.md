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
  },
  "update": { ... }               // 可选:自动更新配置,见「Package.update」节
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
  "size": 1789611,                // 构件字节数(可选,新增包均填充)
  "layout": "shim"                // 可选:flat(默认)| shim
}
```

`files[].from` 是压缩包内相对路径,`files[].to` 是安装后的目标文件名(可省略路径)。多文件包(如 `sysinternals-suite` 含 151 个 exe、`qpdf` 含 qpdf.exe + VC 运行库 DLL)在此完整枚举。

### bundle(`kind: "bundle"` / `installs`)

```jsonc
{
  "name": "build-base",
  "version": "1.1.0",
  "kind": "bundle",
  "commands": [],
  "installs": [ "mingw", "make", "cmake", "ninja", "bsdtar" ],
  "artifacts": {}
}
```

bundle 自身不安装任何文件(`artifacts` 为空、正常不写 `installs` 之外的字段),`wpm install <bundle>` 在下载前一次性展开 `installs`:去重保序、嵌套 bundle 带访问链防环(深度上限 4)、已安装成员跳过且不重下。`wpm info` 以 `Bundle of:` 行显示成员,`wpm installed` 只列出成员(不出现 bundle 名)。

CMake 通过可执行文件的相对路径查找 `../share/cmake-<主版本.次版本>`。WPM 会把无私有 DLL 的可执行文件硬链接到 `bin`，因此两处入口都需要对应的模块树。此包采用 `flat` 布局，先将完整发行目录映射到 `opt/cmake/`，保留原始相对路径。GUI 和 `cmcldeps.exe` 位于 `opt/cmake/bin/`，许可证、贡献者名单和第三方声明位于 `opt/cmake/doc/cmake/`，手册与补全文件保留在 `opt/cmake/man/` 和 `opt/cmake/share/`。随后单独映射三个命令，并把版本目录映射到 `share` 和 `usr/share` 下，避免用整个安装根作为映射目标。更新次版本时需同时核对这两个目录。

### aliases

仅在 flat 包中使用 `aliases` 为已安装的命令创建额外硬链接。元素可以是字符串，或指定 `name` 和 `target` 的对象。省略 `target` 时使用 `commands[0]`。已通过 `commands` 和文件映射提供的名称无需再声明为别名。shim 入口依赖 `shims.map` 中对应的载荷记录，单独创建硬链接无法补齐该记录。整包别名使用 `alias_of`，例如 `git` 指向 `niugit`。

### layout 字段

- `flat`(默认):所有映射文件直接装入 `usr\bin\`,适用于单 exe 包。
- `shim`:载荷(exe + 私有 DLL)自包含安装到 `<root>\opt\<pkg>\`;`usr\bin\<cmd>.exe` 是
  `winuxcmd-shim.exe`(轻量转发器)的硬链接,运行时读 `.wpm\shims.map` 把命令转发到
  `opt\<pkg>\` 下的载荷 exe 并透传退出码。DLL 与真 exe 同目录,天然解析、无跨包冲突;卸载即删目录。
  适用于带 DLL 或多文件的包(ncat/qpdf/gawk/curl/xz/bzip2/sysinternals-suite)。

### shim 载荷的 runtime-tree 规则

载荷 exe 启动后,Windows 按 exe **自身所在目录**解析私有 DLL;RUNTIME_PREFIX 类构建
(rustc 等)还按 exe 所在目录向上剥一层找 `lib\`(sysroot、自包含链接器)。因此
**shim 转发到哪个位置,那个位置就必须是 exe 在其运行时树中的原位**:

1. **载荷解析**。wpm 注册 `shims.map` 时优先取 `opt\<pkg>\<cmd>.exe`;该位置不存在时,
   回退扫描 `files` 里**非目录**映射,取 `to` 文件名(不区分大小写)等于 `<cmd>.exe` 的
   目的路径。整树目录映射到载荷根(`{"from":"python/","to":"./"}`,exe 落在载荷根本身)
   与枚举式文件映射(`{"from":"bin/codex.exe","to":"bin/codex.exe"}`)都成立。
2. **禁止把 exe 从映射树里吊到包根**(`{"from":"bin/x.exe","to":"x.exe"}` 配合
   `{"from":"bin/",...}`):载荷解析优先命中包根副本,吊出的副本脱离同级 DLL 与运行时树,
   动态链接载荷直接 `0xC0000135`(STATUS_DLL_NOT_FOUND),静态链接的只是看起来没事。
   `validate-index.ps1` 对该形态报错。
3. **文件映射不得落入目录映射的子树**(无论先后):文件映射在前会预创建目的,目录映射
   随后要求 `--force`;目录映射在前则文件映射会先 unlink 再链接同一路径,安装失败。
   `validate-index.ps1` 对此报错。需要 exe 留在树内时,把 `bin\` 内容逐文件枚举,
   树的其余部分(lib\ 等)仍用目录映射。
4. **整树平铺到载荷根前先核对几何**:若 exe 在原工具链里与 `lib\` 隔了一层 `bin\`
   (rustc 按 `exe_dir\..\lib` 找 sysroot),把 `bin\` 平铺到载荷根会让 exe 与 `lib\`
   同层,`--version` 能过、编译期 sysroot 失效。保持 `bin\` 原位(`to: "bin/"`)。

### Package.update(自动更新配置)

`update` 段供索引自动更新机器人(`scripts/excavate.py`,由 `.github/workflows/excavator.yml` 每 6 小时驱动)消费,wpm 本体忽略该字段。仿 Scoop 的 `checkver` + `autoupdate`:每包预埋「去哪查最新版」与「新版下载地址怎么拼」,机器人轮询发现新版后下载构件、实测 sha256 + size、校验 `files` 映射在新构件里仍存在,然后**逐包开 PR**(不直推 main、不自动合并;PR 由队长复核、install-smoke 把关)。

```jsonc
"update": {
  "mode": "auto",                 // auto | manual;配不了自动化的包必须显式写 manual + reason,不许缺省
  "source": "github",             // auto 时必填:github | url
  "repo": "BurntSushi/ripgrep",   // source=github:上游仓库
  "tag_template": "v$version",    // source=github:上游 tag 拼法($version 占位;复合 tag 用 tag_regex + $match<Name>)
  "url_templates": {              // 每 arch 一条下载地址模板,占位符见下
    "windows-x64": "https://github.com/.../releases/download/v$version/ripgrep-$version-x86_64-pc-windows-msvc.zip"
  },
  "hash": "download",             // download(下载实测)| sums(读上游校验文件,仍下载交叉验证)
  "mirror": false,                // true:新构件先发布到 unixwin/wpm-artifacts,urls 写 [镜像, 上游]
  "reason": "..."                 // mode=manual 时必填:为什么不能自动化
}
```

- `source: "github"`:取该仓库最新正式 release(跳过 draft / prerelease),用 `tag_template`(或 `tag_regex` + `version_template`)从 tag 还原版本号;`version_from: "asset"` + `asset_regex` 时改从 release 资产文件名提取版本(python-build-standalone 这类日期 tag 仓库)。
- `source: "url"`:`check_url` 返回最新版(纯文本或 JSON;JSON 用 `jsonpath` 取字段),`version_regex` 抓版本号。适用于 dl.k8s.io、HashiCorp checkpoint、go.dev、nodejs.org 这类有机器可读版本端点的官网直链包。端点返回版本列表时用 `jsonpath_list` + `version_field` 逐项扫描,配 `version_reject`(正则)跳过不要的版本(如 nodejs.org 列表最前的下一大版本 alpha)。
- 模板占位符:`$version`、`$version_core`(纯数字点分核心)、`$version_nodot` / `$version_us` / `$version_dash`(点换空 / 下划线 / 连字符)、`$version_mm`(前两段)、`$version_major`、`$tag`(上游原始 tag)、`$tagq`(URL 编码后的 tag)、`$match<Name>`(`tag_regex` 命名组)。
- **自检契约**:任一 auto 配置把当前钉住的版本号喂回模板,必须逐字节还原出当前 `urls[0]`,且当前 tag 必须能解析回当前版本。`python3 scripts/excavate.py --validate` 全量校验;过不了自检的配置不许合入(生成时会降级为 manual 并写明原因,典型如双 arch 钉了不同上游版本)。
- `mirror: true` 只给非 GitHub 直链包(防腐口径:第三方直链必须镜像);GitHub releases 托管的包直链上游,健康巡检盯梢。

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
| `scripts/validate-index.ps1` | 校验 index.json 结构、SHA 摘要、包与命令引用一致性;输出 Packages / Installable / Index-only / Issues |
| `scripts/update-package.ps1` | 新增/更新单个包;自动计算 SHA256(下载)与 size(HEAD Content-Length);支持多文件映射 `-Files "from=to" ...` |
| `scripts/backfill-size.ps1` | 对缺失 `size` 的包通过 HEAD 请求回填字节数 |