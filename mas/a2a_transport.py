"""A2A plumbing shared by both halves, so neither side has to touch protocol details.

Worker side (B):   run_worker('mining', 9101, handle)   where  async def handle(req: TaskRequest) -> TaskResult
Coordinator (A):   client = WorkerClient('http://127.0.0.1:9101');  result, a2a_id = await client.send(req)

Built on the same SDK calls as the instructor's examples/a2a_worker.py and a2a_client.py.
"""
from __future__ import annotations

import traceback
from typing import Awaitable, Callable

import httpx
import uvicorn
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.client.errors import A2AClientError, A2AClientTimeoutError
from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Role,
                       SendMessageRequest, TaskState)
from starlette.applications import Starlette

from mas.contracts import TaskError, TaskRequest, TaskResult, TaskStatus
from scripts.evidence import record

Handler = Callable[[TaskRequest], Awaitable[TaskResult]]


# =============================================================== worker side
class _ContractExecutor(AgentExecutor):
    """Turns an A2A message into a TaskRequest, calls the handler, returns the TaskResult as an artifact."""

    def __init__(self, role: str, handle: Handler):
        self.role, self.handle = role, handle

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        task = context.current_task or new_task_from_user_message(context.message)
        if context.current_task is None:
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)
        text = get_message_text(context.message) or ''
        try:
            req = TaskRequest.from_text(text)
        except Exception as e:  # not a valid TaskRequest -> we cannot produce a TaskResult
            record('a2a.bad_request', agent=self.role, data={'a2a_task_id': task.id, 'error': str(e)[:300]})
            await updater.update_status(state=TaskState.TASK_STATE_FAILED,
                                        message=new_text_message(f'Invalid TaskRequest: {str(e)[:200]}'))
            return

        record('a2a.task_received', agent=self.role, task_id=req.task_id,
               data={'a2a_task_id': task.id, 'kind': req.kind.value, 'pilot': req.pilot,
                     'issued_by': req.issued_by, 'params': req.params})
        await updater.update_status(state=TaskState.TASK_STATE_WORKING,
                                    message=new_text_message(f'{self.role} working on {req.task_id}'))
        try:
            result = await self.handle(req)
        except Exception as e:
            # The handler crashed, but we still know the request, so report a proper failed result.
            record('worker.exception', agent=self.role, task_id=req.task_id,
                   data={'error': repr(e)[:300], 'trace': traceback.format_exc()[-800:]})
            result = TaskResult(task_id=req.task_id, idempotency_key=req.idempotency_key, worker=self.role,
                                pilot=req.pilot, status=TaskStatus.FAILED,
                                error=TaskError(code='worker_exception', message=repr(e)[:300], retryable=True))

        await updater.add_artifact(parts=[new_text_part(text=result.to_text(), media_type='application/json')])
        await updater.update_status(state=TaskState.TASK_STATE_COMPLETED,
                                    message=new_text_message(result.summary or result.status.value))
        record('a2a.result_sent', agent=self.role, task_id=req.task_id,
               data={'a2a_task_id': task.id, 'status': result.status.value, 'summary': result.summary})

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return


def build_worker_app(role: str, port: int, handle: Handler, description: str,
                     skills: list[tuple[str, str]]) -> Starlette:
    """skills: [(skill_id, description), ...] advertised on the Agent Card."""
    card = AgentCard(
        name=f'{role.title()} Worker', description=description, version='1.0.0',
        default_input_modes=['application/json'], default_output_modes=['application/json'],
        capabilities=AgentCapabilities(streaming=False),
        supported_interfaces=[AgentInterface(protocol_binding='JSONRPC', url=f'http://127.0.0.1:{port}',
                                             protocol_version='1.0')],
        skills=[AgentSkill(id=sid, name=sid, description=desc, input_modes=['application/json'],
                           output_modes=['application/json'], tags=['spacemolt', role]) for sid, desc in skills])
    handler = DefaultRequestHandler(agent_executor=_ContractExecutor(role, handle),
                                    task_store=InMemoryTaskStore(), agent_card=card)
    return Starlette(routes=[*create_agent_card_routes(card), *create_jsonrpc_routes(handler, '/')])


def run_worker(role: str, port: int, handle: Handler, description: str, skills: list[tuple[str, str]]) -> None:
    print(f'A2A {role} worker at http://127.0.0.1:{port}/.well-known/agent-card.json')
    uvicorn.run(build_worker_app(role, port, handle, description, skills), host='127.0.0.1', port=port,
                log_level='warning')


# ========================================================== coordinator side
class WorkerUnavailable(RuntimeError):
    """Could not reach the worker (not started, crashed, wrong port). Safe to retry later."""


class WorkerStillRunning(WorkerUnavailable):
    """The worker answered before the task finished (A2A state still WORKING). Re-sending the same
    idempotency_key joins the run in progress, so the coordinator waits and asks again."""


class WorkerClient:
    def __init__(self, url: str, role: str):
        self.url, self.role = url.rstrip('/'), role

    async def send(self, req: TaskRequest) -> tuple[TaskResult, str]:
        """Send one task and wait for its result. Returns (TaskResult, a2a_task_id)."""
        timeout = httpx.Timeout(req.constraints.timeout_seconds + 60, connect=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as http:
                card = await A2ACardResolver(httpx_client=http, base_url=self.url).get_agent_card()
                client = await create_client(agent=card, client_config=ClientConfig(streaming=False,
                                                                                      httpx_client=http))
                message = new_text_message(req.to_text(), role=Role.ROLE_USER)
                final = None
                async for response in client.send_message(SendMessageRequest(message=message)):
                    if response.HasField('task'):
                        final = response.task
        except (httpx.TimeoutException, A2AClientTimeoutError) as e:
            raise WorkerUnavailable(f'{self.role} worker at {self.url} timed out') from e
        except (httpx.TransportError, A2AClientError) as e:
            # The SDK wraps connection failures (e.g. AgentCardResolutionError when nothing listens on the port).
            raise WorkerUnavailable(f'{self.role} worker at {self.url} unreachable: {type(e).__name__}') from e

        if final is None:
            raise WorkerUnavailable(f'{self.role} worker returned no task')
        for artifact in final.artifacts:
            for part in artifact.parts:
                if part.text:
                    return TaskResult.from_text(part.text), final.id
        if final.status.state in (TaskState.TASK_STATE_WORKING, TaskState.TASK_STATE_SUBMITTED):
            raise WorkerStillRunning(f'{self.role} worker still working on A2A task {final.id}')
        raise WorkerUnavailable(f'{self.role} worker finished A2A task {final.id} without a TaskResult '
                                f'(state={final.status.state})')
