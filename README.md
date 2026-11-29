# MoviePilot-Plugins-Hongguo

MoviePilot V3 插件仓库，目前只有一个插件：

| 插件 | 说明 |
|---|---|
| 红果榜单入库（HongguoRank） | 按红果短剧榜单下载最高画质并解密，写入 115 / 本地等存储，生成 NFO、海报和横图；只增不删，定时补新集。 |

## 安装

MoviePilot → 设置 → 插件 → 插件仓库，加入：

```
https://github.com/chicring/MoviePilot-Plugins-Hongguo
```

然后在插件市场搜索「红果榜单入库」安装。插件说明见 [plugins.v3/hongguorank/README.md](plugins.v3/hongguorank/README.md)。

## ohg

`bin/` 下是 [openhongguo](https://github.com/beilunyang/openhongguo) 命令行的 linux amd64 / arm64 构建，基于 PR #25（commit `09a0160`，修复播放接口 x-medusa）。插件里「ohg 下载地址」留空时会自动下载对应架构的版本。openhongguo 以 Apache-2.0 授权，许可证见 `bin/LICENSE-openhongguo`。

仅供学习研究，内容版权归平台所有。
