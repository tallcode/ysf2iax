# YSF ↔ AllStarLink IAXRpt 网关

在 Pi-Star / MMDVM 的 YSF DN（V/D Mode 2）与已有的 AllStarLink Hub 之间双向转发语音。网关监听 YSF Reflector 的 UDP `42000`，以 IAXRpt 账号拨入 Hub 的节点号，并维持一条通话。上行解码 YSF，将 `RADIO_KEY`、8 kHz 语音和 `RADIO_UNKEY` 发给 Hub。下行根据 Hub 的按键状态将音频编码成 YSF 帧，发送给当前已连接且空闲的热点。

## 安装

需要 Python 3.11 或更新版本。YSF 上行使用原版 mbelib `v1.3.0` 的 `libmbe`，下行使用 mbelib-neo `v2.6.15` 的 `libmbe-neo`。两个软件声码器使用不同 ABI，分别配置各自的共享库路径。 [mbelib v1.3.0](https://github.com/szechyjs/mbelib/tree/v1.3.0) · [mbelib-neo v2.6.15](https://github.com/arancormonk/mbelib-neo/releases/tag/v2.6.15)

Debian / Raspberry Pi OS 可以在项目目录内构建两个库。双向编码库需要 CMake 3.20 或更新版本。

```sh
sudo apt install build-essential cmake git python3-venv
git clone --depth 1 --branch v1.3.0 https://github.com/szechyjs/mbelib.git /tmp/ysf2iax-mbelib
mkdir -p deps
cc -O2 -fPIC -shared -o deps/libmbe.so /tmp/ysf2iax-mbelib/*.c -lm
git clone --depth 1 --branch v2.6.15 https://github.com/arancormonk/mbelib-neo.git deps/mbelib-neo-src
cmake -S deps/mbelib-neo-src -B deps/mbelib-neo-build \
  -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX="$PWD/deps/mbelib-neo" -DCMAKE_INSTALL_LIBDIR=lib \
  -DMBELIB_BUILD_TESTS=OFF -DMBELIB_BUILD_EXAMPLES=OFF -DMBELIB_WARNINGS_AS_ERRORS=OFF
cmake --build deps/mbelib-neo-build --parallel
cmake --install deps/mbelib-neo-build
```

在 Linux 上，将 `[vocoder].library` 设为 `"deps/libmbe.so"`，并将 `encoder_library` 设为 `"deps/mbelib-neo/lib/libmbe-neo.so"`。

macOS 可通过 `brew install mbelib cmake` 安装原版 mbelib 和 CMake。原版库位于 `$(brew --prefix mbelib)/lib/libmbe.dylib`，也可以在项目中使用已构建的 `deps/libmbe.dylib`。编码库可以用上面的 mbelib-neo 源码步骤构建，其路径为 `deps/mbelib-neo/lib/libmbe-neo.dylib`。 [Homebrew mbelib](https://formulae.brew.sh/formula/mbelib)

在项目目录安装网关。

```sh
python3 -m venv .venv
.venv/bin/pip install .
cp config.example.toml config.toml
```

## 配置和启动

1. 在 Hub 创建允许访问目标节点号的 **IAXRpt / IAX Direct** 账号。ASL3 的 IAXRpt 用户配置可以从 `[iaxrpt]` 模板继承。目标节点号必须能通过该账号的拨号计划进入 `Rpt(...)`。网关以客户端身份拨入现有节点号。 [AllStarLink IAX Direct 配置](https://allstarlink.github.io/adv-topics/iax-auth/) · [IAXRpt 接入示例](https://py-iax2.readthedocs.io/en/latest/guide/allstarlink.html)
2. 在 `config.toml` 填写 Hub 的 `host`、`port`、`node`、`username` 以及网关自己的 `callsign`。密码可以用 `password`，或由 `password_file` 读取单行文件。密码文件和声码器库的相对路径以配置文件所在目录为准。`node` 是 **Hub 节点号**，`callsign` 是这个客户端给 Hub 显示的身份。
3. 在 `[ysf]` 打开 `bidirectional = true`，并配置下行使用的 `dg_id`，默认 `0`。下行 YSF 源呼号使用 `iax2.callsign`。原有单向配置可继续使用，添加 `bidirectional = true` 和 `encoder_library` 即可开启回传。
4. 运行 `.venv/bin/ysf2iax -c config.toml`。看到 `IAXRpt connected to node …` 表示 Hub 已接通。可以加 `-v` 查网关调试日志。
5. 在 Pi-Star 的 YSFGateway 里添加自定义 YSF Reflector，地址指向网关，端口和配置的 `ysf.port` 一致。使用自定义 `YSFHosts.txt` 的版本可参考下面一行，其他版本按该版本的主机列表格式添加。手台先在 DN 模式和相应 DG-ID 上试呼。 [Pi-Star 自定义 Reflector 配置示例](https://github.com/gridbasedotnet/YSFReflector/blob/main/docs/SETUP.md#5-point-a-hotspotgateway-at-it)

```text
54321;YSF2IAX;Private AllStar Bridge;<网关地址>;42000;000;
```

YSF Reflector 的轮询只携带呼号。如果是私有中继网，可以将监听地址设为内网或 VPN 地址，或按现有防火墙规则只放行授权热点访问这个 UDP 端口。

## 双向话权

- 两个 YSF 用户同时抢话时，第一份有效 VD2 起始帧占用上行。被挡住的一次发射需要等空闲后重新按 PTT。
- Hub 发来 `RADIO_KEY` 时优先回传远端语音，正在上送的 YSF 会立即松键。回传开始时已在发射的热点跳过本轮。回传包带有网关专用标签，网关识别并丢弃被送回的同标签数据包。
- 正常松键、掉线或超时都会终止当前传输。`ptt_lead_ms` 和 `ptt_tail_ms` 用于上行语音。两个方向都用 `rx_timeout_ms` 处理收包中断，用 `max_tx_seconds` 限制单次发射时长。

网关在 IAX 主叫标识前加 `0`，接通后发送 `!NEWKEY!` 协商显式按键，并在持续发射时定期刷新 PTT。如果 Hub 的拨号计划会重写主叫号码或名称，需保留这个前缀。Hub 的 IAXRpt 入口须将远端 `RADIO_KEY` / `RADIO_UNKEY` 发给网关，才能开始和结束 YSF 回传。Hub 自身各中继链路之间的话权仍由 Hub 决定。 [app_rpt 主叫标识处理](https://github.com/AllStarLink/app_rpt/blob/master/apps/app_rpt.c#L7766-L7829) · [app_rpt IAX 文本协议](https://allstarlink.github.io/developers/iaxtext/)

## 本机测试

```sh
.venv/bin/python -m unittest discover -s tests -v
```

测试使用 YSF 协议夹具及本机 UDP 上的 IAX2 对端，覆盖双向音频、两热点抢话、远端抢占、多个热点收听、回环过滤及结束帧丢失。可把 `YSF2IAX_TEST_MBELIB` 和 `YSF2IAX_TEST_ENCODER` 分别设为两个共享库的绝对路径，在同一回环中使用真实声码器。实体站联调时应双向确认首尾语音、松键、热点 DG-ID 及远端与 YSF 同时抢话时的行为。
