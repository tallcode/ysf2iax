import argparse
import asyncio
import logging
from pathlib import Path
import signal
import tomllib

from .config import Config, ConfigError, load_config
from .gateway import YsfGateway
from .iaxrpt import IaxRptClient
from .vocoder import MbeDecoder, MbeEncoder


async def run(config: Config, decoder: MbeDecoder, encoder: MbeEncoder | None = None):
    iax = config.iax2
    client = IaxRptClient(
        iax.host, iax.port, iax.node, iax.username, iax.password, iax.callsign,
        on_remote_ptt=lambda keyed: gateway.hub_ptt(keyed),
        on_remote_audio=lambda pcm: gateway.hub_audio(pcm),
    )
    gateway = YsfGateway(config.ysf, client, decoder, encoder, callsign=iax.callsign)
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    signals = (signal.SIGINT, signal.SIGTERM)
    for signum in signals:
        loop.add_signal_handler(signum, stop.set)

    try:
        transport, _ = await loop.create_datagram_endpoint(
            lambda: gateway, local_addr=(config.ysf.bind, config.ysf.port)
        )
        logging.info("监听 YSF UDP %s:%d", config.ysf.bind, config.ysf.port)
        async with asyncio.TaskGroup() as group:
            iax_task = group.create_task(client.run())
            playout_task = group.create_task(gateway.play())
            try:
                await stop.wait()
            finally:
                gateway.shutdown()
                transport.close()
                playout_task.cancel()
                iax_task.cancel()
    finally:
        for signum in signals:
            loop.remove_signal_handler(signum)


def main() -> int:
    parser = argparse.ArgumentParser(description="YSF ↔ AllStarLink IAXRpt 网关")
    parser.add_argument("-c", "--config", type=Path, default=Path("config.toml"))
    parser.add_argument("-v", "--verbose", action="store_true", help="显示网关调试日志")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.verbose:
        logging.getLogger("ysf2iax").setLevel(logging.DEBUG)

    try:
        config = load_config(args.config)
        decoder = MbeDecoder(config.vocoder_library)
        encoder = MbeEncoder(config.encoder_library) if config.ysf.bidirectional else None
        asyncio.run(run(config, decoder, encoder))
    except (ConfigError, tomllib.TOMLDecodeError, OSError, RuntimeError, UnicodeError) as exc:
        logging.error("%s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
