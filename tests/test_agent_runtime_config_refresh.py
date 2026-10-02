"""refresh_agent_runtime keeps the AgentRuntimeConfig the runtime was built with.

It used to rebuild the agent without ``config=``, so limits such as ``max_token_budget``
silently reverted to their defaults the first time the model configuration changed.
"""

from __future__ import annotations

import asyncio

from automailic.agent_runtime import AgentRuntimeConfig
from automailic.bootstrap import refresh_agent_runtime
from automailic.runtime_bootstrap import AGENT_RUNTIME_CONFIG_KEY, DEFAULT_AGENT_RUNTIME_SECRET_REF
from tests.support_setup_runtime import seed_setup_runtime


def test_refresh_keeps_the_configured_agent_limits(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    custom = AgentRuntimeConfig(max_token_budget=12_345)
    runtime.agent_runtime_config = custom

    async def configure_model_and_refresh() -> None:
        # A loopback endpoint and a test value: refresh only builds the runner, no request is made.
        await runtime.persistence.set_config(
            "tenant_a",
            AGENT_RUNTIME_CONFIG_KEY,
            {"model": "test-model", "base_url": "http://127.0.0.1:9/v1", "secret_ref": DEFAULT_AGENT_RUNTIME_SECRET_REF},
        )
        await runtime.persistence.set_config("tenant_a", DEFAULT_AGENT_RUNTIME_SECRET_REF, "test-value")
        await refresh_agent_runtime(runtime)

    asyncio.run(configure_model_and_refresh())

    assert runtime.agent_runtime is not None
    assert runtime.agent_runtime._config is custom
    assert runtime.agent_runtime._config.max_token_budget == 12_345
