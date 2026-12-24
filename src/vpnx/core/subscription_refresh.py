"""Race a vendor's subscription links and stop the other requests after a usable result."""
import asyncio
from contextlib import AsyncExitStack
from urllib.parse import urljoin, urlsplit

import httpx

from vpnx.core.catalog import DOWNLOAD_HEADERS, MAX_DOWNLOAD, VPNError, parse_profile, parse_yaml, profile_sections, remaining, url

ATTEMPT_SECONDS = 5
ROUND_SECONDS = 15
ATTEMPT_INTERVAL = 1
MAX_IN_FLIGHT = 5
MAX_ATTEMPTS = 11


class RateLimited(VPNError):
    pass


def validated_document(data):
    document = parse_yaml(data)
    nodes, providers, _ = profile_sections(document)
    if not nodes and not providers:
        raise VPNError("订阅未返回节点或节点源")
    return document


async def fetch_attempt(client, address, deadline, *, decode=validated_document):
    try:
        async with asyncio.timeout_at(deadline):
            for _ in range(6):
                async with client.stream("GET", address) as response:
                    location = response.headers.get("location")
                    if location and response.status_code in (301, 302, 303, 307, 308):
                        address = url(urljoin(address, location), https=urlsplit(address).scheme == "https")
                        continue
                    if response.status_code == 429:
                        raise RateLimited("HTTP 429，订阅链接限流，已停止该链接的重试")
                    if not 200 <= response.status_code < 300:
                        raise VPNError(f"HTTP {response.status_code}")
                    data = bytearray()
                    async for chunk in response.aiter_bytes(16384):
                        data.extend(chunk)
                        if len(data) > MAX_DOWNLOAD:
                            raise VPNError("下载超过大小上限")
                    document = await asyncio.to_thread(decode, bytes(data)) if decode else bytes(data)
                    return document, response.headers
            raise VPNError("重定向次数过多")
    except (TimeoutError, httpx.TimeoutException):
        raise VPNError("订阅请求超时") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        # Client error details may include a private subscription URL.
        raise VPNError(f"网络请求失败（{type(error).__name__}）") from None


async def race(address, direct, fallback, cancelled, *, interval=ATTEMPT_INTERVAL,
               attempt_seconds=ATTEMPT_SECONDS, round_seconds=ROUND_SECONDS):
    address = url(address)
    loop = asyncio.get_running_loop()
    pending = set()
    attempts = 0
    last_error = VPNError("订阅请求超时")
    next_attempt = loop.time()
    deadline = next_attempt + round_seconds
    try:
        while pending or attempts < MAX_ATTEMPTS:
            cancelled()
            now = loop.time()
            if now >= deadline:
                break
            if attempts < MAX_ATTEMPTS and len(pending) < MAX_IN_FLIGHT and now >= next_attempt:
                client = fallback if attempts else direct
                pending.add(asyncio.create_task(fetch_attempt(client, address, min(deadline, now + attempt_seconds))))
                attempts += 1
                next_attempt = now + interval

            wait = min(0.2, deadline - now)
            if attempts < MAX_ATTEMPTS and len(pending) < MAX_IN_FLIGHT:
                wait = min(wait, next_attempt - now)
            if not pending:
                await asyncio.sleep(wait)
                continue
            done, _ = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
            cancelled()
            for task in done:
                pending.remove(task)
                try:
                    return task.result()
                except RateLimited:
                    raise
                except VPNError as error:
                    last_error = error
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    raise VPNError(f"已尝试 {attempts} 次，未取得可用订阅：{last_error}")


async def profile_for_link(vendor, address, direct, fallback, cancelled):
    document, headers = await race(address, direct, fallback, cancelled)
    _, providers, _ = profile_sections(document)
    contents = {}
    issues = []
    loop = asyncio.get_running_loop()
    for spec in providers.values():
        if not isinstance(spec, dict) or spec.get("type") != "http":
            continue
        try:
            provider_url = url(spec.get("url"), https=True)
        except VPNError:
            continue  # The profile parser reports the invalid URL for this provider.
        if provider_url in contents:
            continue
        for client in (direct, fallback, fallback):
            cancelled()
            try:
                contents[provider_url], _ = await fetch_attempt(client, provider_url,
                                                               loop.time() + ATTEMPT_SECONDS, decode=None)
                break
            except VPNError as error:
                contents[provider_url] = error
                if isinstance(error, RateLimited):
                    break

    def fetch_provider(provider_url):
        result = contents[provider_url]
        if isinstance(result, VPNError):
            raise result
        return result

    quota = remaining(headers.get("subscription-userinfo", ""))
    try:
        profile = await asyncio.to_thread(parse_profile, vendor, document, quota, issues.append, fetch_provider)
    except VPNError as error:
        if issues:
            raise VPNError(f"{error}。{issues[0]}") from None
        raise
    return profile, issues


async def first_profile(vendor, proxy, cancelled, *, require_complete=False):
    async with AsyncExitStack() as resources:
        options = dict(headers=DOWNLOAD_HEADERS, trust_env=False, timeout=None)
        direct = await resources.enter_async_context(httpx.AsyncClient(**options))
        fallback = await resources.enter_async_context(httpx.AsyncClient(proxy=proxy, **options)) if proxy else direct
        links = {asyncio.create_task(profile_for_link(vendor, address, direct, fallback, cancelled)): index
                 for index, address in enumerate(vendor.urls, 1)}
        pending = set(links)
        errors = {}
        partial = None
        try:
            while pending:
                done, pending = await asyncio.wait(pending, timeout=0.2, return_when=asyncio.FIRST_COMPLETED)
                cancelled()
                for task in done:
                    try:
                        result = task.result()
                    except VPNError as error:
                        errors[links[task]] = error
                        continue
                    except Exception as error:
                        errors[links[task]] = VPNError(f"订阅处理失败（{type(error).__name__}）")
                        continue
                    if not require_complete or not result[1]:
                        return result
                    if partial is None:
                        partial = result
            if partial is not None:
                return partial
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*links, return_exceptions=True)
    if len(errors) == 1:
        raise next(iter(errors.values()))
    details = "；".join(f"第 {index} 条：{error}" for index, error in sorted(errors.items()))
    raise VPNError(f"{len(links)} 条订阅链接均未返回可用节点：{details}")


def download_subscription(vendor, *, proxy, cancelled, require_complete=False):
    # Do not join a timed-out system DNS lookup when returning the round result.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(first_profile(vendor, proxy, cancelled, require_complete=require_complete))
    finally:
        loop.close()
