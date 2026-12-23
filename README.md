# BiliCron

[GitHub](https://github.com/yezijinn/BiliCron) · [Gitee](https://gitee.com/yezijinn/BiliCron) · [下载部署包](https://github.com/yezijinn/BiliCron/releases/latest/download/BiliCron.zip) · [GPL-3.0](LICENSE)

BiliCron 是为飞牛 OS 等 NAS 设计的 B 站定时下载工具。用浏览器绑定账号、订阅 UP 主或榜单，NAS 会自动下载符合条件的新投稿。下载后 7 天内，每次运行都会刷新外挂弹幕，无需重下视频。

- 支持扫码、粘贴 Cookie 和导入 cookies.txt，支持从关注列表勾选订阅。
- 综合热门、每周必看、全站排行榜可独立启用。同一视频命中多个来源时只保存一份。
- 按账号权限选择可用画质，FFmpeg 原流封装 MKV 或 MP4。视频、XML、ASS 和封面同名。
- 默认单 P 平铺，多 P 独立目录。可按 UP 主设置下载位置、发布日期和最近条数。

首次使用请先下载并解压源码，任选下面一种方式安装。用飞牛网页部署无需 SSH。

## 飞牛网页版安装

想直接用鼠标操作，可以在「文件管理」里准备项目目录和视频目录，在项目目录内新建 `data`、`logs`。上传 `Dockerfile`、`requirements.txt`、`main.py`、`archive.py`、`media.py`、`index.html` 六个文件，确保它们在同一层。使用下面的配置时无需另传 .env 或 Compose 文件。

1. 进入「Docker → Compose → 新增项目」，项目名称填 `bilicron`，路径选择刚才放 Dockerfile 的目录。
2. 来源选「创建docker-compose.yml」，粘贴下方配置。将示例 IP 换成飞牛的内网地址，设置独立的随机管理密码，修改视频路径与运行用户。示例中的 1000 和 1001 分别是 UID 和 GID，运行用户需要能读写三个挂载目录。
3. 勾选「创建项目后立即启动」并确认。首次构建需要联网，等状态变成「正在运行」，打开 `http://飞牛内网IP:8787/`。用户名为 `admin`，密码为自己填写的 ADMIN_PASSWORD。请将项目目录设为私有，只在可信内网访问管理页。

~~~yaml
services:
  bilicron:
    build: .
    user: "1000:1001"
    restart: unless-stopped
    ports:
      - "192.168.1.50:8787:8080"
    environment:
      TZ: Asia/Shanghai
      ADMIN_PASSWORD: "请换成自己的随机长密码"
      DOWNLOAD_ROOT: /downloads
    volumes:
      - ./data:/app/data
      - ./logs:/app/logs
      - /vol2/1000/movies/BiliCron:/downloads
    stop_grace_period: 45s
~~~

登录后在「账号绑定」中扫码或导入 Cookie。进入「订阅管理」添加一个 UP 主 UID，最近 N 条先填 1，勾选启用，保存后点「立即运行」。在「下载记录」核对结果。网页里的 `/downloads` 对应上面最后一条挂载的宿主机目录。部署完成后直接跳到[使用](#使用)。

## 命令行安装（可选）

需要 Docker Compose v2。下载源码后进入项目目录，准备好可写的挂载目录和管理密码。首次安装可运行以下命令。

~~~sh
mkdir -p data logs downloads
chmod 700 data logs
if [ ! -e .env ]; then
  umask 077
  cp .env.example .env
  sed -i "s/^PUID=.*/PUID=$(id -u)/;s/^PGID=.*/PGID=$(id -g)/;s/^ADMIN_PASSWORD=.*/ADMIN_PASSWORD=$(openssl rand -hex 18)/" .env
fi
~~~

打开 .env，将 BIND_IP 改成 NAS 的局域网 IP。默认只允许本机访问。可将 MEDIA_DIR 改为飞牛上的绝对路径，确保 PUID、PGID 对它有写入权限。使用 Docker 图形界面时也可以直接复制 .env.example 为 .env，手动填入上述配置与管理密码。

~~~sh
docker compose up -d --build
~~~

打开 http://你的NAS地址:8787/ ，用户名为 admin，密码见 .env 的 ADMIN_PASSWORD。管理页只支持一个管理员，每个实例绑定一个 B 站账号。更新密码或端口后执行 docker compose up -d。仅在可信局域网使用，HTTP 基本认证没有传输加密，远程访问请使用 HTTPS 反向代理或 VPN。不要对外发布端口、.env、数据库、cookies.txt 或个人登录文件。请仅保存有权下载的内容。

| 宿主机 | 容器内 | 用途 |
|---|---|---|
| ./data | /app/data | state.db 存储配置、账号摘要、订阅和分 P 处理状态，cookies.txt 保存明文凭证 |
| ./logs | /app/logs | 滚动日志，每份约 2 MB，另保留 4 份 |
| ./downloads 或 MEDIA_DIR | /downloads | 视频、原生弹幕、外挂字幕和封面 |

可用 MEDIA_DIR 修改默认宿主机目录。需要其他盘时，先为容器运行用户创建可写目录，在 Compose 的 volumes 中增加挂载，例如以下两行，然后重建容器。

~~~yaml
      - /vol1/1000/视频/BiliCron:/downloads/vol1
      - /vol2/1000/视频/BiliCron:/downloads/vol2
~~~

网页使用容器路径，例如 /downloads/vol1/课程。相对路径从 /downloads 开始解析。改变路径或容器格式仅影响新下载，原文件会保留。建议预留当前最大分 P 文件两倍以上的空闲空间，混流期间临时流和输出文件会同时存在。

## 使用

1. 点击右上角绑定 B 站账号。支持客户端扫码、粘贴 Cookie 请求头、上传 Netscape cookies.txt。服务端验证成功后更新凭证。登录摘要显示上一次验证结果，点击检测 Cookie 可重新验证。账号过期后重新绑定。解除绑定会删除本机保存的 Cookie 和同步关注列表，保留手动订阅和已下载文件。请勿提交浏览器全站 Cookie。
2. 通过 UID 添加订阅，或点击同步关注。同步导入的 UP 主默认停用，勾选后参与下一次任务。下载设置可开启每次运行前同步。取消关注后，来自关注列表的条目会隐藏，独立手动订阅保留。
3. 全局默认每人最近 10 条，单人数量留空继承，0 表示不限制条数。日期按上海时区严格晚于所选日，从次日零点开始。先取最新 N 条，再与日期条件取交集。已经下载的投稿占用这 N 个名额，不向前补更旧的投稿。每个 BV 算一条，其下所有 P 都会下载。不同 BV 的系列投稿各自归档。
4. 默认每天上海时间 09:00 运行，五段 Cron 为 0 9 * * *，星期一为 0，也可以使用 mon-fri。立即运行与定时任务共用单任务锁。运行过程中编辑订阅在下次运行时应用。请只运行一个 ASGI worker 和一个容器实例。
5. 页面展示最近 150 条分 P 和最近 100 行日志。SQLite 按 bvid、cid、页码记录路径和各文件状态。下次运行会在仍符合筛选的记录中补齐失败或缺失文件。修改标题时优先复用同一路径下已有归档。不会自动清除较旧文件。接口间及下载任务前随机等待 3 至 8 秒，检测到 412 或 -352 时提前结束该轮，请稍后重试。

## 媒体

优先使用账号实际可访问的高画质档位，同档优先选定的编码。音频优先 FLAC、杜比和高码率 AAC。是否能获取 8K、HDR、杜比视界或 Hi-Res 取决于投稿、账号权限和接口返回。默认 MKV，MP4 与部分音轨或播放器可能不兼容，混流失败时可切换到 MKV。FFmpeg 使用 -map 只选视频和音频，-c copy 无重编码，不嵌入字幕。

下载设置中的目录结构默认为“单 P 平铺，多 P 独立目录”。单 P 文件直接保存在 UP 主或榜单目录，文件名为 YYYYMMDD_标题_BV号，扩展名分别为 .mkv 或 .mp4、.xml、可选 .ass 和 .jpg。多 P 始终使用 YYYYMMDD_标题_BV号 子目录，在里面使用 P01_标题、P02_标题 等文件名，每一 P 的封面、弹幕与视频使用完全相同的文件主名，仅扩展名不同。XML 来自对应 CID 的 B 站原生接口，是下载时的弹幕快照，受接口数量限制。ASS 由该 XML 转换。关闭选项不会删除已生成的文件。

日期一律使用八位数字，例如 20261223。播放时可自动匹配同名的 XML、ASS 和 JPG。历史归档在升级时自动迁移，保留媒体修改时间。

选择“每条视频独立目录”可恢复原有层级。保存时会同步整理已有单 P 的视频和外挂文件，运行期间保存将在本轮结束后执行。不会覆盖冲突的目标文件。切换前请暂停其他应用对媒体文件的写入。

默认结构示例

~~~text
/downloads/
  UP主名/
    YYYYMMDD_标题_BV号.mkv
    YYYYMMDD_标题_BV号.xml
    YYYYMMDD_标题_BV号.ass
    YYYYMMDD_标题_BV号.jpg
  综合热门/
    YYYYMMDD_标题_BV号.mkv
    YYYYMMDD_标题_BV号.xml
  每周必看/
    YYYYMMDD_总标题_BV号/
      P01_分集名.mkv
      P01_分集名.xml
      P01_分集名.ass
      P01_分集名.jpg
      P02_分集名.mkv
      P02_分集名.xml
      P02_分集名.ass
      P02_分集名.jpg
  全站排行榜/
    YYYYMMDD_标题_BV号.mkv
    YYYYMMDD_标题_BV号.xml
~~~

## 维护

~~~sh
docker compose ps
docker compose logs --tail 80
tail -n 50 logs/app.log
~~~

升级前停止服务并备份 .env、data 和 Compose 文件。更新源码后重新构建。B 站接口会变化，更新依赖时请复测登录、投稿、分 P、音视频选择和弹幕转换，尤其是 bilibili-api-python 的内部转换接口。

在安装 FFmpeg 的 Python 3.12 环境中执行以下命令运行离线测试。

~~~sh
python -m pip install -r requirements.txt pytest
python -m pytest -q
~~~

## 榜单和弹幕维护

订阅管理中的榜单表单可独立启用综合热门、每周必看和全站排行榜。单榜默认取前 20 条，最多 50 条。周榜期号默认为 0，跟随最新一期，指定期号可固定下载该期。保存后在下一次手动或定时任务获取榜单快照。展开最近一次榜单可核对来源、名次和 BV 号。

榜单保留原始前 N 名，不因重复补位。榜单与 UP 主规则独立，榜单不受 UP 主的投稿时间和数量限制。单轮按 BV 合并相同投稿，跨轮按 CID 复用已经存在的视频，包括不同订阅源命中、UP 主更名或切换路径和容器格式的情况。不同分 P 的 CID 不同，分别保存。当同一 BV 被多个来源选中时，按 UP 主订阅、全站排行榜、每周必看、综合热门的顺序决定唯一归属。只有命中订阅筛选的投稿才按 UP 主归档。榜单在全局目录下各有一个总文件夹，里面按所选结构存放文件。已归档的视频后来命中更高优先级时，程序会迁移媒体和所有配套文件并更新所有分 P 的数据库路径，不降级、不重新下载。跨盘迁移需要目标盘有足够空间。不会尝试对不同 CID 的二次上传做内容指纹匹配。

每次定时或手动运行均检查全部已下载记录，不受视频是否还在榜单内影响。从媒体首次下载成功起算，未满 168 小时的分 P 重新获取对应 CID 的原生 XML，启用 ASS 时也重新生成 ASS。旧版本升级使用视频文件的修改时间补记下载时间。刷新不改动媒体文件，也不延长七天窗口。超期停止例行刷新，缺失文件仍可在订阅再次命中时补齐。刷新失败请查看日志。

## 许可证与依赖

BiliCron 源码使用 [GPL-3.0-only](LICENSE)。依赖在构建时安装，分别遵循各自许可证。

- [bilibili-api-python](https://github.com/Nemo2011/bilibili-api) 提供登录、投稿、榜单和弹幕接口及内置 Danmaku2ASS。
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) 下载媒体流，[FFmpeg](https://ffmpeg.org/) 无重编码混流。
- [FastAPI](https://github.com/fastapi/fastapi) 提供管理接口，[APScheduler](https://github.com/agronholm/apscheduler) 负责调度。

本项目与哔哩哔哩官方无关。请遵守平台规则，只下载有权保存的内容。提交问题时请删除账号信息、Cookie、扫码图片、个人路径和签名链接。
