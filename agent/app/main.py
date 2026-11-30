"""Entrypoint: build the runtime, then start every enabled messaging adapter
plus the background network sampler in one event loop."""
from __future__ import annotations

import asyncio
import functools
import logging
import signal

from app.config import settings
from app.catalog import catalog_sampler
from app.core import build_app_context, seed_user_ids
from langchain_openai import ChatOpenAI

from app.egress import Notifier, explain_request, resume_loop
from app.messaging.dispatch import Reply, handle_turn
from app.skills_install import _default_run_cmd
from app.metrics import network_sampler
from app.netconns import connection_sampler
from app.scheduler import scheduler_loop


def _configure_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("discord").setLevel(logging.WARNING)


def _explainer() -> ChatOpenAI:
    """Explains egress requests nobody justified; the decider model if set, it's cheaper."""
    small = bool(settings.llm_decider_model)
    return ChatOpenAI(
        model=settings.llm_decider_model if small else settings.llm_model,
        base_url=settings.llm_decider_base_url if small else settings.llm_base_url,
        api_key=settings.llm_decider_api_key if small else settings.llm_api_key,
        temperature=0,
        max_tokens=400,
        max_retries=0,
        timeout=120,
    )


async def amain() -> None:
    log = logging.getLogger("app.main")
    ctx = await build_app_context()

    sampler = asyncio.create_task(
        network_sampler(
            ctx.pool,
            settings.net_sample_interval,
            settings.net_metrics_retention_hours,
        )
    )

    run_cmd = lambda c: _default_run_cmd(c, settings.sandbox_url, settings.sandbox_token)  # noqa: E731
    conns = asyncio.create_task(
        connection_sampler(
            ctx.pool, run_cmd, settings.net_sample_interval, settings.net_metrics_retention_hours
        )
    )
    cataloger = asyncio.create_task(
        catalog_sampler(
            ctx.pool,
            ctx.store,
            seed_user_ids(),
            ctx.agent.baked_tools,
            run_cmd,
            settings.catalog_interval,
        )
    )

    started = []  # (module, handle) pairs
    platforms = settings.enabled_platforms()
    if "telegram" in platforms:
        from app.messaging import telegram_adapter

        started.append((telegram_adapter, await telegram_adapter.start(ctx)))
    if "discord" in platforms:
        from app.messaging import discord_adapter

        started.append((discord_adapter, await discord_adapter.start(ctx)))

    log.info("Started adapters: %s", platforms)

    senders = {
        module.PLATFORM: functools.partial(module.send, handle)
        for module, handle in started
    }
    sched = asyncio.create_task(scheduler_loop(ctx, senders))

    async def resume(origin: dict, prompt: str) -> None:
        platform, user_id, chat_id = origin["platform"], origin["user_id"], origin["chat_id"]
        send = senders.get(platform)
        if send is None or int(user_id) not in settings.allowed_user_ids(platform):
            log.warning("dropping egress resume: %s:%s no longer enabled", platform, user_id)
            return
        try:
            reply = await handle_turn(ctx, platform, user_id, chat_id, prompt, thread=origin["thread"])
        except Exception as exc:  # noqa: BLE001
            log.exception("egress resume turn failed")
            reply = Reply(f"Network access was approved, but resuming the task failed: {exc}")
        await send(chat_id, reply)

    background = [sched, asyncio.create_task(resume_loop(ctx.pool, resume))]
    tg = next((h for m, h in started if m.PLATFORM == "telegram"), None)
    if tg is not None and settings.egress_approver_ids:
        from app.messaging import telegram_adapter

        notifier = Notifier(ctx.pool, functools.partial(telegram_adapter.notify_egress_request, tg),
                            functools.partial(telegram_adapter.notify_egress_text, tg),
                            explain=functools.partial(explain_request, _explainer()))
        background.append(asyncio.create_task(notifier.loop()))
    else:
        log.warning("No Telegram egress approvers: approve egress requests in the dashboard.")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:  # pragma: no cover - non-unix
            pass

    await stop_event.wait()
    log.info("Shutting down…")

    sampler.cancel()
    cataloger.cancel()
    conns.cancel()
    for task in background:
        task.cancel()
    for module, handle in started:
        await module.stop(handle)
    await ctx.close()


def main() -> None:
    _configure_logging()
    settings.validate()
    asyncio.run(amain())


if __name__ == "__main__":
    main()
