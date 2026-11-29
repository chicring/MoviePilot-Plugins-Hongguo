# 红果榜单入库

按红果短剧的榜单（臻果榜、必看榜、热播榜等，可多选）把剧集下载成最高画质，解密后写入 MoviePilot 已配置的存储（115、本地、Alist 等），并生成 Emby/Jellyfin 能直接识别的目录和元数据。

## 目录结构

```
存储目录/
  真人剧|漫剧|AI剧/
    剧名/
      tvshow.nfo
      poster.jpg
      season03-poster.jpg
      Season 03/
        剧名 - S03E001.mp4
```

- 同一系列的多季放在同一个剧目录下，可选把其他季一起入库。
- 只增不删：进过所选榜单的剧都会入库；已入库的剧按周期补新集。
- 元数据来自红果本身（剧名、简介、标签、演员、评分、上线日期），Emby 媒体库建议只开 NFO 读取。

## 依赖

- `ohg`（[openhongguo](https://github.com/beilunyang/openhongguo) 命令行）：设置里留空即可，插件会从本仓库 `bin/` 自动下载；也可以放到插件数据目录 `bin/ohg` 或填自定义路径/地址。
- `ffmpeg`（MoviePilot 镜像自带）。
- 红果签名失效时，可部署 openhongguo-signer 并在设置里填签名服务地址。

仅供学习研究，内容版权归平台所有。
