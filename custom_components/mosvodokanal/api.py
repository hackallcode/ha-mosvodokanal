"""Mosvodokanal personal cabinet client, reverse-engineered from its ExtJS frontend."""
from __future__ import annotations

import gzip
import json
import socket
import ssl
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import certifi

BASE_URL = "https://onewind.mosvodokanal.ru/"
API_URL = BASE_URL + "api/"
REQUEST_TIMEOUT = 180  # reports take a minute and more at the end of the period

# The site does not send its GlobalSign intermediate certificate.
INTERMEDIATE_CERT = Path(__file__).with_name("gsgccr3dvtlsca2020.pem")


class MvkError(Exception):
    pass


class MvkAuthError(MvkError):
    pass


class MvkCaptchaError(MvkAuthError):
    pass


@dataclass
class Account:
    account_id: str
    contract: str
    address: str
    active: bool


def build_ssl_context() -> ssl.SSLContext:
    """Blocking: run in an executor."""
    ctx = ssl.create_default_context(cafile=certifi.where())
    ctx.load_verify_locations(cafile=str(INTERMEDIATE_CERT))
    return ctx


def _num(value: Any) -> float | None:
    try:
        return round(float(str(value).replace(",", ".")), 2)
    except (TypeError, ValueError):
        return None


class MvkClient:
    """Keeps one cabinet session and logs in again when the cabinet answers 401."""

    def __init__(self, login: str, password: str, ssl_context: ssl.SSLContext) -> None:
        self._login = login
        self._password = password
        self._ssl = ssl_context
        self._session: aiohttp.ClientSession | None = None
        self._logged_in = False

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None
        self._logged_in = False

    async def _new_session(self) -> aiohttp.ClientSession:
        await self.close()
        # mosvodokanal.ru DNS refuses AAAA queries; idle keep-alive connections die between polls
        connector = aiohttp.TCPConnector(family=socket.AF_INET, ssl=self._ssl, force_close=True)
        self._session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            headers={
                "X-Requested-With": "XMLHttpRequest",
                # the frontend sends a random UUID
                "X-CSRF-Token": str(uuid.uuid4()),
            },
        )
        return self._session

    @staticmethod
    async def _decode(resp: aiohttp.ClientResponse) -> Any:
        body = await resp.read()
        if body[:2] == b"\x1f\x8b":  # gzip without Content-Encoding happens
            body = gzip.decompress(body)
        text = body.decode("utf-8", "replace")
        try:
            return json.loads(text)
        except ValueError:
            return text

    async def _request(self, command: str, data: dict | None, json_body: Any, method: str) -> tuple[int, Any]:
        if self._session is None:
            raise MvkError("no cabinet session")
        try:
            async with self._session.request(method, API_URL + command, data=data,
                                             json=json_body) as resp:
                return resp.status, await self._decode(resp)
        except TimeoutError as err:
            raise MvkError(f"{command}: no answer in {REQUEST_TIMEOUT} s") from err
        except aiohttp.ClientError as err:
            raise MvkError(f"{command}: {err}") from err

    async def _call(self, command: str, data: dict | None = None, json_body: Any = None,
                    method: str = "POST") -> Any:
        if not self._logged_in:
            await self.login()
        status, res = await self._request(command, data, json_body, method)
        if status == 401:
            await self.login()
            status, res = await self._request(command, data, json_body, method)
        if status >= 400:
            raise MvkError(f"{command}: HTTP {status}")
        return res

    async def login(self, captcha: str = "") -> dict:
        """A captcha is checked on the session that loaded its image, so it keeps the session."""
        if not captcha or self._session is None:
            session = await self._new_session()
            try:
                async with session.get(BASE_URL) as resp:  # session cookie
                    await resp.read()
            except (aiohttp.ClientError, TimeoutError) as err:
                raise MvkError(f"the site is unreachable: {err or 'timeout'}") from err
        status, res = await self._request("login", {"username": self._login, "password": self._password,
                                                    "captcha": captcha}, None, "POST")
        if status >= 400 and status != 401:
            raise MvkError(f"login: HTTP {status}")
        if not isinstance(res, dict):  # a maintenance page, not a rejected password
            raise MvkError("the cabinet answered the login with no JSON")
        if res.get("authenticated") is True:
            self._logged_in = True
            return res
        if res.get("showCaptcha"):
            raise MvkCaptchaError("the cabinet asks for a captcha, enter it when HA asks to log in again")
        raise MvkAuthError("wrong login or password")

    async def captcha_image(self) -> tuple[str, bytes]:
        """Content type and image of a new login captcha for the current session."""
        if self._session is None:
            raise MvkError("no cabinet session")
        params = {"width": 135, "height": 45, "rnd": uuid.uuid4().hex}
        try:
            async with self._session.get(API_URL + "Captcha/login-test.png", params=params) as resp:
                if resp.status != 200 or not resp.content_type.startswith("image/"):
                    raise MvkError(f"captcha: HTTP {resp.status} {resp.content_type}")
                return resp.content_type, await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise MvkError(f"captcha: {err or 'timeout'}") from err

    async def report(self, report_id: str, **filters: Any) -> list[dict]:
        params = [{"type": k, "value": str(v)} for k, v in filters.items()]
        res = await self._call("ReportFormData/get", {
            "reportId": report_id, "parameterList": json.dumps(params), "start": 0, "limit": 100})
        return res.get("list", []) if isinstance(res, dict) else []

    async def accounts(self) -> list[Account]:
        register = await self.report("NATURAL_PERSON_USER_ACCOUNT_REGISTER")
        active = {a.get("VALUE"): a.get("DESCRIPTION", "") for a in await self.report("ACTIVE_USER_ACCOUNT")}
        return [
            Account(
                account_id=a["ID"],
                contract=a.get("DOG_TAG", ""),
                address=a.get("ADR_NAME_FULL", ""),
                active=a["ID"] in active and "Расторгнут" not in active[a["ID"]],
            )
            for a in register
        ]

    async def contract_info(self, account_id: str) -> dict:
        row = (await self.report("NATURAL_PERSON_ACCOUNT_INFO", ACCOUNT_ID=account_id) or [{}])[0]
        holder = (row.get("CLI_ZAK_NAME") or "").strip()
        return {
            "holder": holder.title() if holder.isupper() else holder,
            "contract_date": row.get("DOG_DATE"),
            "contract_state": row.get("DOG_SOST"),
            "contract_type": " ".join((row.get("DOG_TYPE") or "").split()) or None,
            "contract_since": row.get("BEG_DATE"),
            "object_type": row.get("OBJ_TYPE_DESCR"),
            "flat": row.get("FLAT_NUMBER"),
            "area": _num(row.get("SQUARE")),
            "residents": int(row["POPULATION"]) if str(row.get("POPULATION", "")).isdigit() else None,
            "owners": int(row["OWNER_COUNT"]) if str(row.get("OWNER_COUNT", "")).isdigit() else None,
            "delivery": row.get("DOG_TYPE_DELIVERY_DOC_NAME"),
            "social_benefits": row.get("SOCIAL_BENEFITS_EXISTS") == "Y",
            "tariff_supply": _num(row.get("TAX_VP")),
            "tariff_drainage": _num(row.get("TAX_VO")),
            "tariff_basis": row.get("TAX_REMARK") if row.get("TAX_REMARK") not in (None, "-") else None,
        }

    async def period(self) -> dict:
        res = await self._call("GetActivePeriod/readActivePeriod", method="GET")
        return res if isinstance(res, dict) else {}

    async def status(self, account_id: str) -> dict:
        period = await self.period()
        debt = (await self.report("USER_ACCOUNT_DEBT", ACCOUNT_ID=account_id) or [{}])[0]
        history = await self.report("NATURAL_PERSON_METER_READ_REQUEST_HISTORY", ACCOUNT_ID=account_id)
        sent = sorted((h for h in history if h.get("REQUEST_STATUS_CD") in ("REGISTERED", "POSTED")),
                      key=lambda h: h.get("METER_READ_DATE") or "", reverse=True)
        bills = sorted(await self.report("NATURAL_PERSON_ACCOUNT_BILL_REGISTER", ACCOUNT_ID=account_id),
                       key=lambda b: b.get("DOC_DATE") or "", reverse=True)
        meters = await self.report("ACCOUNT_METER_REGISTER", ACCOUNT_ID=account_id)
        period_date = period.get("defaultMeterReadDate")
        last = sent[0] if sent else {}
        bill = bills[0] if bills else {}
        return {
            "period_active": bool(period.get("active")),
            "period_start": period.get("periodStart"),
            "period_end": period.get("periodEnd"),
            "period_date": period_date,
            "sent_this_period": any(h.get("METER_READ_DATE") == period_date for h in sent),
            "debt": _num(debt.get("DEBT_AMT")),
            "prepayment": _num(debt.get("PREPAYMENT_AMT")),
            "prebill_status": debt.get("MR_PREBILL_STATUS"),
            "last_sent_period": last.get("METER_READ_DATE"),
            "last_sent_at": last.get("POSTED_DTTM"),
            "last_bill_date": bill.get("DOC_DATE"),
            "last_bill_sum": _num(bill.get("CGS_SUM")),
            "last_bill_status": bill.get("VST_DOC_STATUS_DESCR"),
            "meters": {
                m.get("PRODUCTION_TAG"): {
                    "serial": m.get("PRODUCTION_TAG"),
                    "water": m.get("WATER_TYPE_ABBR"),
                    "value": _num(m.get("METER_READING_VALUE")),
                    "next_check": m.get("NEXT_CHECK_DATE"),
                    "type": m.get("TYPE_NAME"),
                }
                for m in meters if m.get("PRODUCTION_TAG")
            },
        }

    async def send_readings(self, account_id: str, contract: str, values: dict[str, float],
                            dry_run: bool = False) -> dict:
        out: dict[str, Any] = {"contract": contract, "dry_run": dry_run, "meters": []}
        period = await self.period()
        out["period_start"], out["period_end"] = period.get("periodStart"), period.get("periodEnd")
        if not period.get("active"):
            out["error"] = "the submission period is closed"
            return out
        request = await self._call("NewMeterReadRequest/getOrCreateMeterReadRequest",
                                   {"accountId": account_id})
        request_id = request.get("requestId") if isinstance(request, dict) else None
        if not request_id:
            out["error"] = "the cabinet did not open a submission request"
            return out
        rows = await self.report("NATURAL_PERSON_METER_READ_REQUEST_PART_DATA_REESTR",
                                 REQUEST_ID=request_id)
        beans, problems = [], []
        info = f"Показания по договору №{contract} : \n"
        for row in rows:
            serial = row.get("PRODUCTION_TAG")
            prev = _num(row.get("PREV_METER_READING_VALUE")) or 0
            value = int(values[serial]) if serial in values else None
            if value is None:
                problems.append(f"no reading for meter {serial}")
            elif value < prev:
                problems.append(f"meter {serial}: {value} is below the previous {int(prev)}")
            out["meters"].append({"serial": serial, "water": row.get("WATER_TYPE_ABBR"),
                                  "prev": prev, "value": value})
            beans.append({
                "id": row.get("ID"),
                "requestElementId": row.get("REQUEST_ELEMENT_ID"),
                "eventTypeCode": row.get("REGISTER_POINT_EVENT_TYPE_CODE"),
                "commentId": row.get("WEB_METER_READING_COMMENT_ID"),
                "meterReadingValue": value,
                "fileId": row.get("FILE_ID"),
            })
            info += (f"Счётчик №{serial},Марка ПУ:{row.get('METER_TYPE_ABBR')},"
                     f"Предыдущие показания:{row.get('PREV_METER_READING_VALUE')},"
                     f"Текущие показания:{value},Тип воды:{row.get('WATER_TYPE_NAME')}\n")
        unknown = set(values) - {r.get("PRODUCTION_TAG") for r in rows}
        if unknown:
            problems.append("meters not in the contract: " + ", ".join(sorted(unknown)))
        if not rows:
            problems.append("the request has no meters")
        if problems:
            out["error"] = "; ".join(problems)
            return out
        body = {"accountId": account_id, "skipValidation": False,
                "meterReadDataPartBeans": beans, "infoData": info}
        if dry_run:
            return out
        res = await self._call("NaturalPersonMeterRead/send", json_body=body)
        out["response"] = res
        out["ok"] = isinstance(res, dict) and res.get("requestStatus") in ("POSTED", "REGISTERED")
        if not out["ok"]:
            out["error"] = "the cabinet rejected the readings: " + json.dumps(res, ensure_ascii=False)[:300]
        return out
