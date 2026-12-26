import os
import base64
import asyncio
import time
from email.utils import parsedate_to_datetime
from typing import List, Dict, Any, Optional

import httpx
from fastapi import HTTPException


class CodeExecutionService:
    BATCH_SIZE = 20  # Judge0's default MAX_SUBMISSION_BATCH_SIZE
    HTTP_CONCURRENCY = 5
    # Give up once no submission has finished for MAX_ATTEMPTS polls AND
    # MAX_ATTEMPTS * POLL_INTERVAL seconds of waiting.
    MAX_ATTEMPTS = 10
    POLL_INTERVAL = 0.5
    POLL_DELAYS = (0.25, 0.25, 0.5, 0.5, 0.5)
    MAX_POLL_DELAY = 0.75
    RATE_LIMIT_BUDGET = 5.0  # max total wait on 429s for one request

    def __init__(self, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.base_url = os.getenv("JUDGE0_BASE_URL", "https://judge0-ce.p.rapidapi.com")
        self.rapidapi_key = os.getenv("JUDGE0_RAPIDAPI_KEY")
        self.rapidapi_host = os.getenv("JUDGE0_RAPIDAPI_HOST", "judge0-ce.p.rapidapi.com")

        if not self.rapidapi_key:
            raise RuntimeError("JUDGE0_RAPIDAPI_KEY is not set")

        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._batch_supported = True

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(transport=self._transport, timeout=20.0)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _headers(self) -> Dict[str, str]:
        return {
            "x-rapidapi-host": self.rapidapi_host,
            "x-rapidapi-key": self.rapidapi_key,
            "content-type": "application/json",
        }

    @staticmethod
    def _retry_after(resp: httpx.Response) -> Optional[float]:
        value = resp.headers.get("retry-after")
        if not value:
            return None
        try:
            return float(value)
        except ValueError:
            pass
        try:
            return parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return None

    async def _request(
        self,
        method: str,
        path: str,
        limit: Optional[asyncio.Semaphore] = None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Sends one Judge0 request, waiting out 429s within RATE_LIMIT_BUDGET."""
        limit = limit or asyncio.Semaphore(1)
        waited = 0.0
        backoff = 0.5
        while True:
            async with limit:
                resp = await self._get_client().request(
                    method,
                    f"{self.base_url}{path}",
                    headers=self._headers(),
                    **kwargs,
                )
            if resp.status_code != 429:
                return resp
            delay = self._retry_after(resp)
            delay = backoff if delay is None else max(delay, 0.1)
            if waited + delay > self.RATE_LIMIT_BUDGET:
                return resp
            await asyncio.sleep(delay)
            waited += delay
            backoff *= 2

    @staticmethod
    async def _gather(coros) -> List[Any]:
        """asyncio.gather that cancels the remaining tasks if one fails."""
        tasks = [asyncio.ensure_future(c) for c in coros]
        try:
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    @staticmethod
    def _build_payload(language_id: int, source_code: str, stdin: str) -> Dict[str, Any]:
        return {
            "language_id": language_id,
            "source_code": base64.b64encode(source_code.encode()).decode(),
            "stdin": base64.b64encode(stdin.encode()).decode(),
        }

    async def _submit_to_judge0(
        self,
        payload: Dict[str, Any],
        limit: Optional[asyncio.Semaphore] = None,
    ) -> str:
        """
        Creates a submission and returns the Judge0 token.
        Equivalent to:
          curl --request POST \
               --url 'https://judge0-ce.p.rapidapi.com/submissions?base64_encoded=true&fields=*' ...
        """
        resp = await self._request(
            "POST",
            "/submissions?base64_encoded=true&fields=*",
            limit,
            json=payload,
        )

        if resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=502,
                detail=f"Judge0 submit error: {resp.status_code}",
            )

        data = resp.json()
        token = data.get("token")
        if not token:
            raise HTTPException(status_code=502, detail="No token returned by Judge0")

        return token

    async def _get_submission(
        self,
        token: str,
        limit: Optional[asyncio.Semaphore] = None,
    ) -> Dict[str, Any]:
        """
        Equivalent to the curl you posted:
          curl --request GET \
               --url 'https://judge0-ce.p.rapidapi.com/submissions/{token}?base64_encoded=true&fields=*'
        """
        resp = await self._request(
            "GET",
            f"/submissions/{token}?base64_encoded=true&fields=*",
            limit,
        )

        if resp.status_code not in (200, 201):
            raise HTTPException(
                status_code=502,
                detail=f"Judge0 get error: {resp.status_code}",
            )

        return resp.json()

    def _batch_unsupported(self, resp: httpx.Response) -> bool:
        # Judge0 with batching disabled answers 400 "batched submissions are not allowed".
        if resp.status_code in (404, 405) or (
            resp.status_code in (400, 403) and "batch" in resp.text.lower()
        ):
            self._batch_supported = False
            return True
        return False

    async def _submit_chunk(
        self,
        payloads: List[Dict[str, Any]],
        limit: asyncio.Semaphore,
    ) -> List[str]:
        if self._batch_supported:
            resp = await self._request(
                "POST",
                "/submissions/batch?base64_encoded=true",
                limit,
                json={"submissions": payloads},
            )
            if not self._batch_unsupported(resp):
                # 422 is returned when every item fails validation.
                data = resp.json() if resp.status_code in (200, 201, 422) else None
                if not isinstance(data, list):
                    raise HTTPException(
                        status_code=502,
                        detail=f"Judge0 submit error: {resp.status_code}",
                    )
                tokens = [item.get("token") for item in data if item.get("token")]
                if len(tokens) != len(payloads):
                    # Per-item validation errors are a 422 on the single endpoint.
                    if any(item and not item.get("token") for item in data):
                        detail = "Judge0 submit error: 422"
                    else:
                        detail = "No token returned by Judge0"
                    raise HTTPException(status_code=502, detail=detail)
                return tokens

        return await self._gather(self._submit_to_judge0(p, limit) for p in payloads)

    async def _fetch_chunk(
        self,
        tokens: List[str],
        limit: asyncio.Semaphore,
    ) -> List[Dict[str, Any]]:
        if self._batch_supported:
            resp = await self._request(
                "GET",
                f"/submissions/batch?tokens={','.join(tokens)}&base64_encoded=true"
                "&fields=token,status,stdout,stderr,time,memory",
                limit,
            )
            if not self._batch_unsupported(resp):
                if resp.status_code not in (200, 201):
                    raise HTTPException(
                        status_code=502,
                        detail=f"Judge0 get error: {resp.status_code}",
                    )
                submissions = resp.json().get("submissions") or []
                if len(submissions) != len(tokens) or not all(submissions):
                    # Unknown token: a 404 on the single endpoint.
                    raise HTTPException(status_code=502, detail="Judge0 get error: 404")
                return submissions

        return await self._gather(self._get_submission(t, limit) for t in tokens)

    def _chunks(self, items: List[Any]) -> List[List[Any]]:
        return [items[i:i + self.BATCH_SIZE] for i in range(0, len(items), self.BATCH_SIZE)]

    async def _wait_for_results(
        self,
        tokens: List[str],
        fetch,
    ) -> List[Dict[str, Any]]:
        """
        Polls until every submission is finished, or none has finished for a while.
        fetch(tokens) returns their submissions in the same order. Unfinished
        submissions are returned with their last known status.
        """
        latest: Dict[str, Dict[str, Any]] = {}
        pending = list(tokens)
        polls = 0
        idle_polls = 0
        idle_wait = 0.0

        while pending:
            delay = (
                self.POLL_DELAYS[polls]
                if polls < len(self.POLL_DELAYS)
                else self.MAX_POLL_DELAY
            )
            await asyncio.sleep(delay)
            polls += 1
            idle_polls += 1
            idle_wait += delay

            latest.update(zip(pending, await fetch(pending)))

            # Judge0 status IDs: 1 = In Queue, 2 = Processing, >=3 = finished
            still_pending = [
                t for t in pending
                if (latest[t].get("status", {}).get("id") or 0) < 3
            ]
            if len(still_pending) < len(pending):
                idle_polls = 0
                idle_wait = 0.0
            elif (
                idle_polls >= self.MAX_ATTEMPTS
                and idle_wait >= self.MAX_ATTEMPTS * self.POLL_INTERVAL
            ):
                break
            pending = still_pending

        return [latest[t] for t in tokens]

    async def _call_judge0(
        self,
        language_id: int,
        source_code: str,
        stdin: str = "",
    ) -> Dict[str, Any]:
        """
        High-level wrapper:
          1) POST submission (get token)
          2) Poll GET /submissions/{token} until finished or timed out
        """
        token = await self._submit_to_judge0(
            self._build_payload(language_id, source_code, stdin)
        )

        async def fetch(pending: List[str]) -> List[Dict[str, Any]]:
            return [await self._get_submission(pending[0])]

        return (await self._wait_for_results([token], fetch))[0]

    async def _execute_many(
        self,
        language_id: int,
        source_code: str,
        stdins: List[str],
    ) -> List[Dict[str, Any]]:
        """Runs the code once per stdin; results are in the order of stdins."""
        limit = asyncio.Semaphore(self.HTTP_CONCURRENCY)
        payloads = [self._build_payload(language_id, source_code, s) for s in stdins]

        submitted = await self._gather(
            self._submit_chunk(chunk, limit) for chunk in self._chunks(payloads)
        )
        tokens = [token for chunk in submitted for token in chunk]

        async def fetch(pending: List[str]) -> List[Dict[str, Any]]:
            fetched = await self._gather(
                self._fetch_chunk(chunk, limit) for chunk in self._chunks(pending)
            )
            return [item for chunk in fetched for item in chunk]

        return await self._wait_for_results(tokens, fetch)

    @staticmethod
    def _decode_output(value: Optional[str]) -> str:
        if not value:
            return ""
        try:
            return base64.b64decode(value).decode()
        except Exception:
            return value

    async def run_code(
        self,
        language_id: int,
        source_code: str,
        stdin: str = "",
    ) -> Dict[str, Any]:
        """
        Single execution, no scoring.
        """
        result = await self._call_judge0(
            language_id=language_id,
            source_code=source_code,
            stdin=stdin,
        )

        stdout = self._decode_output(result.get("stdout"))
        stderr = self._decode_output(result.get("stderr"))

        return {
            "status": result["status"]["description"],
            "stdout": stdout,
            "stderr": stderr,
            "time": result.get("time"),
            "memory": result.get("memory"),
        }

    async def evaluate_code(
        self,
        language_id: int,
        source_code: str,
        test_cases: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Evaluate against multiple test cases with weights.
        test_cases: [{ id, input, expectedOutput, weight }]
        """
        if not test_cases:
            raise HTTPException(status_code=400, detail="No test cases provided")

        total_weight = sum(float(tc.get("weight", 1.0)) for tc in test_cases)
        passed_weight = 0.0
        total_time = 0.0
        detailed_results: List[Dict[str, Any]] = []

        results = await self._execute_many(
            language_id=language_id,
            source_code=source_code,
            stdins=[tc.get("input", "") for tc in test_cases],
        )

        for tc, result in zip(test_cases, results):
            tc_id = tc.get("id", "")
            expected_output = tc.get("expectedOutput", "")
            weight = float(tc.get("weight", 1.0))

            status_desc = result["status"]["description"]
            stdout = self._decode_output(result.get("stdout"))
            stderr = self._decode_output(result.get("stderr"))
            time_used = float(result.get("time") or 0.0)
            memory_used = result.get("memory")

            total_time += time_used

            passed = (
                status_desc == "Accepted"
                and stdout.strip() == expected_output.strip()
            )
            if passed:
                passed_weight += weight

            detailed_results.append(
                {
                    "testCaseId": tc_id,
                    "status": status_desc,
                    "passed": passed,
                    "stdout": stdout,
                    "stderr": stderr,
                    "time": time_used,
                    "memory": memory_used,
                }
            )

        score = passed_weight / total_weight if total_weight > 0 else 0.0

        return {
            "score": score,
            "passedWeight": passed_weight,
            "totalWeight": total_weight,
            "totalExecutionTime": total_time,
            "results": detailed_results,
        }
