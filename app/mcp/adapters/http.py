"""
HTTP Protocol Adapter for Web/Mobile clients with OAuth 2.1 support
File: app/mcp/adapters/http.py
"""

import asyncio
import json
import os
import time
import logging
from datetime import datetime
from typing import Dict, Any, Optional
from uuid import uuid4
from fastapi import FastAPI, Request, Header, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from app.mcp.adapters.base import ProtocolAdapter
from app.mcp.core.models import MCPRequest, MCPResponse
from app.config.app_config import get_app_config
from app.mcp.oauth.middleware import (
    OAuthMiddleware,
    OptionalOAuthToken,
    ValidatedOAuthToken,
    RequiredOAuthToken,
    create_protected_resource_metadata_response,
)
from app.mcp.oauth import endpoints as oauth_endpoints


class HTTPAdapter(ProtocolAdapter):
    """Simple HTTP protocol adapter using FastAPI"""

    def __init__(self, engine, config: Dict[str, Any]):
        self.engine = engine
        self.config = config
        self.app = None
        self.logger = None

        # Initialize OAuth configuration
        self.oauth_config = get_app_config().oauth

        # Check MCP_REQUIRE_AUTH and OAUTH_ENABLED settings
        # Only use OAuth if BOTH conditions are met:
        # 1. OAUTH_ENABLED = true
        # 2. Either MCP_REQUIRE_AUTH = false OR OAuth is properly configured
        from app.config.mcp_config import get_mcp_auth_config

        mcp_require_auth, mcp_api_key = get_mcp_auth_config()

        # Store authentication configuration as instance variables
        self.mcp_require_auth = mcp_require_auth
        self.mcp_api_key_expected = mcp_api_key

        use_oauth = self.oauth_config.enabled and (
            not mcp_require_auth
            or (self.oauth_config.issuer and self.oauth_config.audience)
        )

        self.oauth_enabled = use_oauth
        self._access_logger = logging.getLogger("uvicorn.error")

    def set_logger(self, logger):
        self.logger = logger

    def create_app(self):
        """Create FastAPI application with OAuth 2.1 support"""
        app = FastAPI(
            title="MoJoAssistant MCP Server",
            version="1.0.0",
            description="MCP Server with OAuth 2.1 support for Claude Connectors",
        )

        # Enhanced CORS for OAuth
        app.add_middleware(
            CORSMiddleware,
            allow_origins=["*"],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*", "Authorization"],  # Include Authorization header
        )

        @app.middleware("http")
        async def request_trace_middleware(request: Request, call_next):
            """
            Attach/propagate request ID and emit a single structured access line.
            """
            request_id = request.headers.get("x-request-id") or str(uuid4())
            request.state.request_id = request_id
            start = time.perf_counter()
            response = None
            error_text = None
            try:
                response = await call_next(request)
                return response
            except Exception as exc:
                error_text = str(exc)
                raise
            finally:
                elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
                if response is not None:
                    response.headers["X-Request-ID"] = request_id
                access_logger = self.logger or self._access_logger
                if access_logger:
                    method = request.method
                    path = request.url.path
                    query = request.url.query or ""
                    status_code = response.status_code if response is not None else 500
                    cf_ray = request.headers.get("cf-ray")
                    cf_ip = request.headers.get("cf-connecting-ip")
                    forwarded_for = request.headers.get("x-forwarded-for")
                    remote_ip = request.client.host if request.client else "-"
                    access_logger.info(
                        "access request_id=%s method=%s path=%s query=%s status=%s latency_ms=%s remote_ip=%s "
                        "x_forwarded_for=%s cf_connecting_ip=%s cf_ray=%s error=%s",
                        request_id,
                        method,
                        path,
                        query,
                        status_code,
                        elapsed_ms,
                        remote_ip,
                        forwarded_for,
                        cf_ip,
                        cf_ray,
                        error_text or "",
                    )

        # Initialize OAuth middleware if enabled
        if self.oauth_config.enabled:
            oauth_middleware = OAuthMiddleware(self.oauth_config)
            app.middleware("http")(oauth_middleware)

        # Discord bot task handle, HITL manager, and Messenger manager — kept so shutdown can clean up
        _discord_task: asyncio.Task = None
        _hitl_manager = None
        _messenger_manager = None

        # Add startup and shutdown event handlers
        @app.on_event("startup")
        async def startup_event():
            """Application startup event handler"""
            nonlocal _discord_task, _hitl_manager, _messenger_manager
            if self.logger:
                self.logger.info("MCP Server startup initiated")

                # Log configuration status
                self.logger.info(f"OAuth enabled: {self.oauth_config.enabled}")
                if self.oauth_config.enabled:
                    self.logger.info(f"OAuth issuer: {self.oauth_config.issuer}")
                    self.logger.info(f"OAuth audience: {self.oauth_config.audience}")

                # Initialize memory system if needed
                try:
                    if hasattr(self.engine, "memory_service"):
                        # Memory service is initialized in __init__, just log status
                        if hasattr(self.engine.memory_service, "multi_model_enabled"):
                            multi_enabled = (
                                self.engine.memory_service.multi_model_enabled
                            )
                            self.logger.info(
                                f"Memory service ready (multi-model: {multi_enabled})"
                            )
                        else:
                            self.logger.info("Memory service ready")

                    if hasattr(self.engine, "knowledge_service"):
                        # Knowledge service typically doesn't need explicit initialization
                        self.logger.info("Knowledge service ready")

                    self.logger.info("MCP Server startup complete")
                except Exception as e:
                    self.logger.error(f"Error during startup initialization: {e}")

            _sched = getattr(
                getattr(self.engine, "tool_registry", None), "scheduler", None
            )

            # Start legacy HITL adapters (must happen before Discord bot so the
            # DiscordHITLAdapter registers itself with discord_gateway before on_ready fires)
            try:
                from app.mcp.adapters.hitl.manager import HITLManager, init_shared_manager
                _hitl_manager = HITLManager.load_from_config()
                if _sched is not None:
                    _hitl_manager.set_scheduler(_sched)
                await _hitl_manager.start()
                init_shared_manager(_hitl_manager)
                if self.logger:
                    self.logger.info(
                        "[hitl] started %d adapter(s)", len(_hitl_manager)
                    )
            except Exception as exc:
                if self.logger:
                    self.logger.warning("[hitl] manager startup failed: %s", exc)

            # Start MessengerManager (unified SDK: Discord, Telegram, community plugins)
            try:
                from app.mcp.adapters.messenger.manager import (
                    MessengerManager,
                    init_shared_manager as init_messenger,
                )
                _messenger_manager = MessengerManager()
                _messenger_manager.load_from_config()
                if _sched is not None:
                    _messenger_manager.set_scheduler(_sched)
                await _messenger_manager.start()
                init_messenger(_messenger_manager)
                # Wire into scheduler so _broadcast() reaches all adapters
                if _sched is not None:
                    _sched._messenger_manager = _messenger_manager
                if self.logger:
                    self.logger.info(
                        "[messenger] started %d adapter(s)", len(_messenger_manager)
                    )
            except Exception as exc:
                if self.logger:
                    self.logger.warning("[messenger] manager startup failed: %s", exc)

            # Telegram hub: the owner's working channel with their assistants (not a notification sink)
            try:
                from app.mcp.adapters.telegram_hub import build_hub
                from app.scheduler.resource_pool import get_shared_resource_manager
                _hub = build_hub(lambda: get_shared_resource_manager(logger=self.logger), scheduler=_sched)
                if _hub is not None:
                    await _hub.start()
                    self._telegram_hub = _hub
            except Exception as exc:
                if self.logger:
                    self.logger.error("[telegram_hub] startup failed: %s", exc, exc_info=True)

            # Telegram member bots: one fixed assistant for one non-owner person each (config-driven)
            try:
                from app.mcp.adapters.telegram_member_bot import build_member_bots
                from app.scheduler.resource_pool import get_shared_resource_manager
                self._telegram_member_bots = build_member_bots(
                    lambda: get_shared_resource_manager(logger=self.logger), scheduler=_sched)
                for _bot in self._telegram_member_bots:
                    await _bot.start()
            except Exception as exc:
                if self.logger:
                    self.logger.error("[telegram_member_bot] startup failed: %s", exc, exc_info=True)

            # Start Discord community bot if enabled
            if os.getenv("ENABLE_DISCORD_BOT", "false").lower() in ("true", "1", "yes"):
                token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
                if token:
                    try:
                        from app.community.discord_gateway import (
                            DiscordCommunityConfig, start_bot_async,
                        )
                        cfg = DiscordCommunityConfig.from_env()
                        _discord_task = asyncio.create_task(
                            start_bot_async(cfg), name="discord_community_bot"
                        )
                        if self.logger:
                            self.logger.info(
                                f"[discord_gateway] bot task started (role={cfg.role_id})"
                            )
                    except Exception as e:
                        if self.logger:
                            self.logger.warning(f"[discord_gateway] failed to start: {e}")
                else:
                    if self.logger:
                        self.logger.warning(
                            "[discord_gateway] ENABLE_DISCORD_BOT=true but "
                            "DISCORD_BOT_TOKEN is empty — bot not started"
                        )

        @app.on_event("shutdown")
        async def shutdown_event():
            """Application shutdown event handler"""
            nonlocal _discord_task, _hitl_manager, _messenger_manager
            if _discord_task and not _discord_task.done():
                _discord_task.cancel()
                try:
                    await _discord_task
                except asyncio.CancelledError:
                    pass
                if self.logger:
                    self.logger.info("[discord_gateway] bot stopped")

            if _hitl_manager is not None:
                await _hitl_manager.stop()

            if _messenger_manager is not None:
                await _messenger_manager.stop()

            if self.logger:
                self.logger.info("MCP Server shutdown initiated")

                # Cleanup memory system
                try:
                    if hasattr(self.engine, "memory_service"):
                        # Check if memory service has explicit cleanup methods
                        if hasattr(self.engine.memory_service, "close"):
                            await self.engine.memory_service.close()
                        elif hasattr(self.engine.memory_service, "cleanup"):
                            await self.engine.memory_service.cleanup()
                        self.logger.info("Memory service cleanup complete")

                    if hasattr(self.engine, "knowledge_service"):
                        # Check if knowledge service has explicit cleanup methods
                        if hasattr(self.engine.knowledge_service, "close"):
                            await self.engine.knowledge_service.close()
                        elif hasattr(self.engine.knowledge_service, "cleanup"):
                            await self.engine.knowledge_service.cleanup()
                        self.logger.info("Knowledge service cleanup complete")

                    self.logger.info("MCP Server shutdown complete")
                except Exception as e:
                    self.logger.error(f"Error during shutdown cleanup: {e}")

        # OAuth 2.1 Protected Resource Metadata endpoint
        @app.get("/.well-known/oauth-protected-resource")
        async def oauth_protected_resource_metadata(request: Request):
            """OAuth 2.1 Protected Resource Metadata per RFC"""
            if not self.oauth_config.enabled:
                return JSONResponse(
                    content={"error": "OAuth not enabled"}, status_code=501
                )
            # Get base URL from request
            base_url = f"{request.url.scheme}://{request.url.netloc}"
            return create_protected_resource_metadata_response(self.oauth_config, base_url)

        # OAuth-protected MCP endpoint for Claude Connectors
        @app.post("/oauth")
        async def handle_oauth_mcp_request(
            raw_request: Request, token: RequiredOAuthToken
        ):
            """OAuth-protected MCP endpoint for Claude Connectors"""
            return await self._process_mcp_request(raw_request, token.user_id)

        # Root GET endpoint - Server info and OAuth discovery
        @app.get("/")
        async def root_info():
            """Root endpoint - provides server info"""
            info = {
                "name": "MoJoAssistant MCP Server",
                "version": "1.0.0",
                "status": "running",
                "protocol": "MCP",
                "endpoints": {
                    "mcp": "POST /",
                    "oauth_mcp": "POST /oauth",
                    "health": "GET /health",
                    "task_events": "GET /events/tasks",
                },
            }

            # Add OAuth discovery if enabled
            if self.oauth_config.enabled and self.oauth_config.authorization_endpoint:
                info["oauth"] = {
                    "enabled": True,
                    "discovery": "GET /.well-known/oauth-authorization-server",
                }

            return info

        # Original MCP endpoint - validates OAuth if provided
        @app.post("/")
        async def handle_mcp_request(
            raw_request: Request,
            token: ValidatedOAuthToken = None,
            mcp_api_key: Optional[str] = Header(None, alias="MCP-API-Key"),
            mcp_env_api_key: Optional[str] = Header(None, alias="MCP_API_KEY"),
            authorization: Optional[str] = Header(None),
        ):
            """
            Original MCP endpoint - enforces authentication based on MCP_REQUIRE_AUTH

            Authentication logic:
            - If MCP_REQUIRE_AUTH=true: Requires EITHER valid OAuth token OR valid MCP-API-Key
            - If MCP_REQUIRE_AUTH=false: Allows all requests (no auth required)
            - Special case: When OAuth enabled, allow requests with NO credentials (for OAuth discovery)
              but still validate credentials if they ARE provided
            """
            # Check if authentication is required
            if self.mcp_require_auth:
                # Extract provided API key from headers
                provided_api_key = mcp_api_key or mcp_env_api_key

                # Check what credentials were provided
                has_valid_oauth = token is not None
                has_valid_api_key = provided_api_key and provided_api_key == self.mcp_api_key_expected
                has_any_credentials = (token is not None) or (provided_api_key is not None)

                # Decision logic when MCP_REQUIRE_AUTH=true:
                # 1. Valid OAuth token → Allow
                # 2. Valid API key → Allow
                # 3. No valid credentials → Block
                #
                # Note: OAuth discovery endpoints (/.well-known/*) are separate routes
                # and don't go through this check, so OAuth flow can still complete

                if has_valid_oauth or has_valid_api_key:
                    # Valid authentication provided
                    if self.logger:
                        auth_method = "OAuth" if has_valid_oauth else "API key"
                        self.logger.debug(f"Request authenticated via {auth_method}")
                else:
                    # Block: no valid credentials provided
                    from fastapi import HTTPException, status
                    if self.logger:
                        self.logger.warning(f"MCP_REQUIRE_AUTH blocked: has_oauth={has_valid_oauth}, has_api_key={bool(provided_api_key)}, api_key_valid={has_valid_api_key}")
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Authentication required: provide valid Bearer token or MCP-API-Key header",
                        headers={"WWW-Authenticate": 'Bearer realm="MCP Server"'}
                    )

            user_id = token.user_id if token else None
            return await self._process_mcp_request(raw_request, user_id)

        # Include OAuth Authorization Server endpoints if enabled
        if self.oauth_config.enabled and self.oauth_config.enable_authorization_server:
            app.include_router(oauth_endpoints.router)
            if self.logger:
                self.logger.info("OAuth Authorization Server endpoints enabled")

        # Dashboard — read-only monitoring UI at /dashboard
        from app.dashboard.router import router as dashboard_router
        app.include_router(dashboard_router)
        if self.logger:
            self.logger.info("Dashboard mounted at /dashboard")

        # OpenAI-compatible proxy — /v1/models and /v1/chat/completions
        from app.dashboard.openai_proxy import router as openai_router
        app.include_router(openai_router)
        if self.logger:
            self.logger.info("OpenAI-compatible proxy mounted at /v1")

        # HITL reply endpoint — used by ntfy action buttons, not the dashboard
        from app.mcp.routers.hitl import router as hitl_router, set_scheduler as _hitl_set_scheduler
        app.include_router(hitl_router)
        if hasattr(self.engine, "tool_registry") and hasattr(self.engine.tool_registry, "scheduler"):
            _hitl_set_scheduler(self.engine.tool_registry.scheduler)
        if self.logger:
            self.logger.info("HITL reply endpoint mounted at /api/hitl")

        # WeCom callback webhook — verification handshake + inbound messages
        from app.mcp.routers.wecom import router as wecom_router
        app.include_router(wecom_router)
        if self.logger:
            self.logger.info("WeCom callback webhook mounted at /api/wecom")

        @app.get("/health")
        async def health_check():
            uptime = time.time() - self.engine.start_time
            return {"status": "healthy", "uptime": round(uptime, 2)}

        # Enhanced health endpoint with memory usage
        @app.get("/api/health")
        async def api_health():
            from app.mcp.adapters.health import api_health_check
            return await api_health_check(self.engine)

        # SSE endpoint for real-time task notifications
        @app.get("/events/tasks")
        async def task_events():
            """Server-Sent Events stream for task lifecycle events."""
            from fastapi.responses import StreamingResponse
            from app.mcp.adapters.sse import SSENotifier, format_sse

            notifier = self._get_notifier()
            if notifier is None:
                return JSONResponse(
                    content={"error": "SSE notifier not available"},
                    status_code=503,
                )

            async def event_generator():
                queue = await notifier.subscribe()
                try:
                    while True:
                        try:
                            event = await asyncio.wait_for(queue.get(), timeout=30.0)
                            event_type = event.pop("event_type", "message")
                            yield format_sse(event_type, event)
                        except asyncio.TimeoutError:
                            # Keepalive comment
                            yield ": keepalive\n\n"
                except asyncio.CancelledError:
                    pass
                finally:
                    await notifier.unsubscribe(queue)

            return StreamingResponse(
                event_generator(),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        self.app = app
        return app

    def _get_notifier(self):
        """Get the SSE notifier from the engine's tool registry."""
        try:
            if hasattr(self.engine, "tool_registry"):
                return getattr(self.engine.tool_registry, "_sse_notifier", None)
        except Exception:
            pass
        return None

    async def _process_mcp_request(
        self, raw_request: Request, user_id: Optional[str] = None
    ) -> JSONResponse:
        """
        Shared MCP request processing logic

        Args:
            raw_request: FastAPI Request object
            user_id: Optional user ID from OAuth token (for audit/isolation)

        Returns:
            JSONResponse: MCP response
        """
        try:
            body = await raw_request.json()

            # Validate JSON-RPC 2.0 format
            if not isinstance(body, dict):
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    },
                    status_code=400,
                )

            if "jsonrpc" not in body or body.get("jsonrpc") != "2.0":
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "error": {"code": -32600, "message": "Invalid Request"},
                    },
                    status_code=400,
                )

            if "method" not in body:
                return JSONResponse(
                    content={
                        "jsonrpc": "2.0",
                        "id": body.get("id"),
                        "error": {"code": -32600, "message": "Invalid Request"},
                    },
                    status_code=400,
                )

            # Create MCP request with optional user context
            mcp_request = MCPRequest(
                method=body.get("method", ""),
                params=body.get("params", {}),
                request_id=body.get("id"),
                auth_token=user_id,  # Use user_id for context
            )

            if self.logger:
                auth_info = f" (user: {user_id})" if user_id else ""
                self.logger.debug(f"HTTP received: {mcp_request.method}{auth_info}")

            mcp_response = await self.engine.process_request(mcp_request)

            if mcp_response is None:
                return JSONResponse(content={}, status_code=202)

            return JSONResponse(content=mcp_response.to_dict())

        except json.JSONDecodeError:
            return JSONResponse(
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
                status_code=400,
            )
        except Exception as e:
            if self.logger:
                self.logger.error(f"HTTP request error: {e}")
            return JSONResponse(
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32603, "message": "Internal error"},
                },
                status_code=500,
            )

    async def receive_request(self) -> Optional[MCPRequest]:
        raise NotImplementedError("HTTP adapter uses FastAPI for request handling")

    async def send_response(self, response: Optional[MCPResponse]):
        raise NotImplementedError("HTTP adapter uses FastAPI for response handling")

    async def run(self, host: str = "0.0.0.0", port: int = 8000, reload: bool = False):
        """Run HTTP server

        Args:
            host: Host to bind to
            port: Port to bind to
            reload: Enable auto-reload on code changes (development only)
        """
        import uvicorn
        import os

        if not self.app:
            self.app = self.create_app()

        if self.logger:
            self.logger.info(f"Starting HTTP server on {host}:{port}")
            if reload:
                self.logger.info("Auto-reload enabled (development mode)")

        # Check if we're in development mode
        is_dev = os.getenv("ENVIRONMENT", "production").lower() in ["development", "dev"]
        use_reload = reload or is_dev

        config = uvicorn.Config(
            self.app,
            host=host,
            port=port,
            log_level="info",
            reload=use_reload,
            reload_dirs=["./app"] if use_reload else None
        )
        server = uvicorn.Server(config)

        try:
            await server.serve()
        except Exception as e:
            if self.logger:
                self.logger.error(f"HTTP server error: {e}")
            raise
