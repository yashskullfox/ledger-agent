"""
parsers/broker_z.py  –  Broker Z activity statement parser
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from ledger_agent.core.exceptions import ParserGap
from ledger_agent.core.intelligence.owner_draws import apply_owner_draw_rule
from ledger_agent.core.logging_setup import get_logger
from ledger_agent.core.models import (
    AccountSnapshot,
    ParsedStatement,
    Position,
    PositionType,
    RealisedTrade,
    StatementType,
    Transaction,
    TransactionType,
)
from ledger_agent.core.parsers.base import BaseStatementParser, normalize_instrument
from ledger_agent.core.parsers.registry import ParserRegistry

log = get_logger(__name__)

try:
    from private.institutions import BROKER_Z as _CFG  # type: ignore
except ImportError:
    _CFG = {"detect": []}


TERM_UNKNOWN_TAG = "term_unknown"


def _trade_coding(term: str, gain_loss: Decimal, symbol: str) -> tuple[str, str, list[str]]:
    """C-02: COA code, name and tags for a realised trade.

    Long-term → 4011 / 5075 (Schedule K only); short-term → 4010 / 5070.  A trade whose
    term the statement does not state is booked short-term and tagged ``term_unknown``
    so the self-audit can count it.
    """
    gain = gain_loss >= 0
    if term == "long":
        code, name = ("4011", "Long-Term Capital Gain") if gain else ("5075", "Long-Term Capital Loss")
        return code, name, ["long", "realised", symbol]
    code, name = ("4010", "Realised Trading Gains") if gain else ("5070", "Realised Trading Losses")
    tags = ["short", "realised", symbol]
    if term != "short":
        tags.append(TERM_UNKNOWN_TAG)
    return code, name, tags


def _term_from_codes(codes: str | None) -> str:
    """C-02: holding term from the trade's Code column ("C;LT", "C;ST", "O" …).

    ``LT`` = long-term P/L, ``ST`` = short-term P/L.  Neither (or both, a mixed-lot
    close that cannot be split from one row) → ``"unknown"``.
    """
    tokens = {tok.strip().upper() for tok in (codes or "").split(";")}
    has_lt, has_st = "LT" in tokens, "ST" in tokens
    if has_lt and not has_st:
        return "long"
    if has_st and not has_lt:
        return "short"
    return "unknown"


_SUMMARY_HEAD_RE = re.compile(r"^Realized\s*&\s*Unrealized\s+Performance\s+Summary", re.IGNORECASE)
_SUMMARY_END_RE = re.compile(
    r"^(?:Notes|Cash Report|Open Positions|Mark-to-Market|Month\s*&|Financial Instrument|"
    r"Trades|Dividends|Fees)\b", re.IGNORECASE)
# The four realised columns, in this order, open the row's figures (after Cost Adj.).
_SUMMARY_COLS_RE = re.compile(
    r"S\s*/\s*T\s+Profit\s+S\s*/\s*T\s+Loss\s+L\s*/\s*T\s+Profit\s+L\s*/\s*T\s+Loss",
    re.IGNORECASE)
# Cost Adj., realised S/T and L/T profit/loss + total, the same five unrealised, total.
_SUMMARY_FIGURES = 12
_SUMMARY_NUM_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?|--")


def _summary_state(profit: str, loss: str) -> str:
    """"zero" / "nonzero" / "missing" for one term's profit and loss columns."""
    if "--" in (profit, loss):
        return "missing"
    values = (Decimal(profit.replace(",", "")), Decimal(loss.replace(",", "")))
    return "nonzero" if any(values) else "zero"


def _realized_summary(text: str) -> tuple[bool, bool, dict[str, tuple[str, str]]]:
    """Read the per-symbol "Realized & Unrealized Performance Summary".

    Returns (section present, known S/T + L/T column order present,
    {instrument: (short-term state, long-term state)}).  Rows are read only under the
    known column header; an instrument listed twice keeps its non-zero states.
    """
    present = columns = active = ordered = False
    rows: dict[str, tuple[str, str]] = {}
    rank = {"zero": 0, "nonzero": 1, "missing": 2}
    for line in text.splitlines():
        stripped = line.strip()
        if _SUMMARY_HEAD_RE.match(stripped):
            present = active = True
            continue
        if not active:
            continue
        if _SUMMARY_END_RE.match(stripped):
            active = ordered = False
            continue
        if _SUMMARY_COLS_RE.search(stripped):
            columns = ordered = True
            continue
        if not ordered or stripped.startswith("Total"):
            continue
        tokens = stripped.split()
        if tokens and not _SUMMARY_NUM_RE.fullmatch(tokens[-1]):
            tokens.pop()  # trailing Code column
        name, figures = tokens[:-_SUMMARY_FIGURES], tokens[-_SUMMARY_FIGURES:]
        if not name or not all(_SUMMARY_NUM_RE.fullmatch(f) for f in figures):
            continue
        symbol = normalize_instrument(" ".join(name))
        state = (_summary_state(figures[1], figures[2]),
                 _summary_state(figures[3], figures[4]))
        old = rows.get(symbol, state)
        rows[symbol] = (max(old[0], state[0], key=rank.get),
                        max(old[1], state[1], key=rank.get))
    return present, columns, rows


def _term_from_summary(state: tuple[str, str] | None) -> str:
    """"short" / "long" only when exactly one term has a figure and the other is zero."""
    if state == ("nonzero", "zero"):
        return "short"
    if state == ("zero", "nonzero"):
        return "long"
    return "unknown"


_CODE_TAIL_RE = re.compile(r"\s([A-Za-z]{1,4}(?:;[A-Za-z]{1,4})*)$")


@ParserRegistry.register
class BrokerZParser(BaseStatementParser):
    PARSER_ID = "broker_z"
    INSTITUTION = "Broker Z"

    @classmethod
    def can_parse(cls, text: str) -> bool:
        if not _CFG.get("detect"):
            return False
        upper = text.upper()
        has_inst = all(tok in upper for tok in _CFG["detect"])
        return has_inst and (
            "ACTIVITY STATEMENT" in upper or "ACCOUNT STATEMENT" in upper
        )

    def parse(self, pdf_path: Path) -> ParsedStatement:
        raw_text = self.extract_text(pdf_path)
        period, year = self._extract_period(raw_text)
        account_no = self._extract_account_number(raw_text)
        entity_name = self._extract_entity_name(raw_text)

        snapshot = self._parse_cash_report(raw_text, period)
        positions = self._parse_positions(raw_text, period, year)
        trades = self._parse_trades(raw_text, period, year)
        txns = self._parse_cash_transactions(raw_text, period, year)
        txns.extend(self._parse_interest(raw_text, period, year))

        for trade in trades:
            code, name, tags = _trade_coding(trade.term, trade.gain_loss, trade.symbol)
            txns.append(Transaction(
                account_id="",
                date=trade.settlement_date or date(int(period[:4]), int(period[5:7]), 1),
                description=f"{'GAIN' if trade.gain_loss >= 0 else 'LOSS'} – {trade.symbol}: {trade.description}",
                raw_description=trade.description,
                amount=trade.gain_loss,
                transaction_type=TransactionType.SELL,
                statement_period=period,
                coa_code=code,
                coa_name=name,
                tags=tags,
            ))

        return ParsedStatement(
            parser_id=self.PARSER_ID,
            statement_type=StatementType.BROKERAGE,
            institution=self.INSTITUTION,
            account_number_masked=self.mask_account(account_no),
            statement_period=period,
            entity_name=entity_name,
            transactions=txns,
            positions=positions,
            snapshot=snapshot,
            raw_text=raw_text,
            source_file=str(pdf_path),
        )

    def _extract_period(self, text: str) -> tuple[str, int]:
        m = re.search(
            r"(?:Period|From)[:\s]+(\d{4}-\d{2}-\d{2})\s*(?:to|-)\s*(\d{4}-\d{2}-\d{2})",
            text, re.IGNORECASE,
        )
        if m:
            d = self.parse_date(m.group(2))
            if d:
                return self.period_from_date(d), d.year
        m2 = re.search(
            r"(\d{4}-\d{2}-\d{2})\s+(?:to|-)\s+(\d{4}-\d{2}-\d{2})",
            text,
        )
        if m2:
            d = self.parse_date(m2.group(2))
            if d:
                return self.period_from_date(d), d.year
        m3 = re.search(
            r"(?:January|February|March|April|May|June|July|August|September|October|November|December)"
            r"\s+\d{1,2},\s+(\d{4})",
            text, re.IGNORECASE,
        )
        if m3:
            from dateutil import parser as _dp
            try:
                d = _dp.parse(m3.group(0)).date()
                return self.period_from_date(d), d.year
            except Exception:
                pass
        return "0000-00", 0

    def _extract_account_number(self, text: str) -> str:
        m = re.search(r"\b(U\d{7,})\b", text)
        if m:
            return m.group(1)
        m2 = re.search(r"Account[:\s]+([A-Z]\d{6,})", text, re.IGNORECASE)
        if m2:
            return m2.group(1)
        return "0000"

    def _extract_entity_name(self, text: str) -> str:
        for line in text.splitlines():
            stripped = line.strip()
            if re.match(r"^[A-Z][A-Z0-9 _&,.-]+?(?:LLC|INC|CORP|CO|LTD)$", stripped):
                return stripped
            m_line = re.match(
                r"^Name:?\s+([A-Z0-9\s&,._-]+?(?:LLC|INC|CORP|CO|LTD))\b",
                stripped,
                re.IGNORECASE,
            )
            if m_line:
                return m_line.group(1).strip()
        m = re.search(
            r"Name:?\s+([A-Z0-9\s&,._-]+?(?:LLC|INC|CORP|CO|LTD))\b",
            text,
            re.IGNORECASE,
        )
        if m:
            return m.group(1).strip()
        m_gen = re.search(r"Name:\s*(.+)", text, re.IGNORECASE)
        if m_gen:
            return m_gen.group(1).strip()
        return "UNKNOWN ENTITY"

    def _parse_cash_report(self, text: str, period: str) -> AccountSnapshot:
        def _find(pattern: str) -> Decimal | None:
            m = re.search(pattern, text, re.IGNORECASE)
            if m:
                raw = m.group(1).replace(",", "")
                try:
                    return Decimal(raw)
                except Exception:
                    return None
            return None

        ending = _find(r"Ending Cash\s+([-\d,.]+)")
        beginning = _find(r"Starting Cash\s+([-\d,.]+)")
        deposits = _find(r"Deposits\s+([\d,.]+)")
        withdrawals = _find(r"Withdrawals\s+([\d,.]+)")
        margin_bal = _find(r"Margin balance\s+[-–]?([-\d,.]+)")
        gross_nav = _find(r"Net Asset Value\s+([\d,.]+)")

        if gross_nav is None:
            # Fallback: search for the last Total line in the NAV section.
            # In Broker Z statements, the 4th decimal number is ending NAV.
            nav_sec = _extract_text_section(
                text,
                r"Net Asset Value",
                r"^(?:Mark-to-Market|Time Weighted|Trades|Open Positions|Financial Instrument)",
            )
            if not nav_sec:
                idx = text.find("Net Asset Value")
                if idx != -1:
                    nav_sec = text[idx:idx + 2000]
            if nav_sec:
                total_lines = [
                    line.strip() for line in nav_sec.splitlines()
                    if line.strip().startswith("Total")
                ]
                if total_lines:
                    last_total = total_lines[-1]
                    nums = re.findall(r"[-–\d,]+\.\d{2}", last_total)
                    if len(nums) >= 4:
                        try:
                            clean_num = nums[3].replace(",", "").replace("–", "-")
                            gross_nav = Decimal(clean_num)
                        except Exception:
                            # Keep fallback parsing non-fatal; caller handles missing NAV.
                            gross_nav = None
                    elif nums:
                        try:
                            clean_num = nums[-1].replace(",", "").replace("–", "-")
                            gross_nav = Decimal(clean_num)
                        except Exception:
                            # Keep fallback parsing non-fatal; caller handles missing NAV.
                            gross_nav = None

        try:
            from ledger_agent.core.audit import audit as _audit
        except Exception:
            _audit = None

        if ending is None:
            if _audit:
                _audit("parser.field_absent",
                       institution=self.INSTITUTION,
                       statement_period=period,
                       field="ending_balance",
                       reason="Ending Cash pattern not found")
            raise ParserGap(
                institution=self.INSTITUTION,
                statement_period=period,
                missing_fields=["ending_balance"],
            )

        if gross_nav is None and _audit:
            _audit("parser.field_absent",
                   institution=self.INSTITUTION,
                   statement_period=period,
                   field="gross_asset_value",
                   reason="Net Asset Value pattern not found")

        return AccountSnapshot(
            account_id="",
            statement_period=period,
            ending_balance=ending or Decimal("0"),
            beginning_balance=beginning,
            gross_asset_value=gross_nav,
            margin_balance=margin_bal if margin_bal and margin_bal < 0 else None,
            total_credits=deposits,
            total_withdrawals=withdrawals,
        )

    _TRADE_RE = re.compile(
        r"^([A-Z0-9_]{1,12})\s+"
        r"(\d{4}-\d{2}-\d{2})[\s,\d:]+?"
        r"([-\d,.]+)\s+"
        r"([-\d,.]+)\s+"
        r"([-\d,.]+)\s*$",
        re.MULTILINE,
    )

    _TRADE_DETAIL_RE = re.compile(
        r"^([A-Z0-9_]{1,12})\s+"
        r"([-\d,.]+)\s+"
        r"([\d,.]+)\s+"
        r"([\d,.]+)\s+"
        r"([-\d,.]+)\s+"
        r"([-\d,.]+)\s+"
        r"([-\d,.]+)\s+"
        r"([-\d,.]+)\s+"
        r"([-\d,.]+)"
        r"(?:\s+([A-Z;]+))?$"
    )

    _OPTION_TRADE_TOTAL_RE = re.compile(
        r"^Total\s+"
        r"(?P<symbol>[A-Z0-9_]{1,12}\s+\d{1,2}[A-Z]{3}\d{2}\s+[\d.]+\s+[CP])\s+"
        r"(?P<quantity>[-\d,.]+|--)\s+"
        r"(?P<proceeds>[-\d,.]+|--)\s+"
        r"(?P<comm_fee>[-\d,.]+|--)\s+"
        r"(?P<basis>[-\d,.]+|--)\s+"
        r"(?P<realized_pl>[-\d,.]+|--)\s+"
        r"(?P<mtm_pl>[-\d,.]+|--)\s*$"
    )

    def _parse_trades(self, text: str, period: str, year: int) -> list[RealisedTrade]:
        section = _extract_text_section(
            text,
            r"Trades\s*$\s*Symbol Date/Time",
            r"^(?:Dividends|Fees|Cash Report|Open Positions|Financial Instrument)",
        )
        if not section:
            section = _extract_text_section(
                text,
                r"Trades",
                r"^(?:Dividends|Fees|Cash Report|Open Positions|Financial Instrument)",
            )

        trades: list[RealisedTrade] = []
        current_date: date | None = None
        date_re = re.compile(r"^(\d{4}-\d{2}-\d{2})")

        # Option lots print as detail rows (with a Code column) followed by a "Total"
        # row that carries the realised P/L; collect the detail rows' codes per group.
        group_codes: set[str] = set()
        codes_for_total: set[str] = set()

        for line in section.splitlines():
            stripped = line.strip()
            dm = date_re.match(stripped)
            if dm:
                current_date = self.parse_date(dm.group(1))
                continue
            tm = self._TRADE_DETAIL_RE.match(stripped)
            if not tm and not stripped.startswith("Total"):
                cm = _CODE_TAIL_RE.search(stripped)
                if cm:
                    group_codes.update(cm.group(1).upper().split(";"))
            if tm:
                symbol = normalize_instrument(tm.group(1))
                try:
                    realized_pl = Decimal(tm.group(8).replace(",", ""))
                except Exception:
                    continue
                if realized_pl == 0:
                    continue
                trades.append(RealisedTrade(
                    account_id="",
                    statement_period=period,
                    symbol=symbol,
                    description=symbol,
                    gain_loss=realized_pl,
                    term=_term_from_codes(tm.group(10)),
                    settlement_date=current_date or date(year, int(period[5:7]), 1),
                ))
                continue

            if stripped.startswith("Total"):
                codes_for_total, group_codes = group_codes, set()
            om = self._OPTION_TRADE_TOTAL_RE.match(stripped)
            if om:
                symbol = normalize_instrument(om.group("symbol"))
                try:
                    realized_pl = Decimal(
                        om.group("realized_pl").replace(",", "").replace("--", "0")
                    )
                except Exception:
                    continue
                if realized_pl == 0:
                    continue
                trades.append(RealisedTrade(
                    account_id="",
                    statement_period=period,
                    symbol=symbol,
                    description=symbol,
                    gain_loss=realized_pl,
                    term=_term_from_codes(";".join(sorted(codes_for_total))),
                    settlement_date=current_date or date(year, int(period[5:7]), 1),
                ))

        if not trades:
            for m in self._TRADE_RE.finditer(section):
                symbol = normalize_instrument(m.group(1))
                trade_date = self.parse_date(m.group(2))
                try:
                    realized_pl = Decimal(m.group(5).replace(",", ""))
                except Exception:
                    continue
                if realized_pl == 0:
                    continue
                trades.append(RealisedTrade(
                    account_id="",
                    statement_period=period,
                    symbol=symbol,
                    description=symbol,
                    gain_loss=realized_pl,
                    term="unknown",  # this layout has no Code column
                    settlement_date=trade_date,
                ))

        # C-24: where the Code column states no term, take it from the realised summary.
        _, _, summary = _realized_summary(text)
        for trade in trades:
            if trade.term == "unknown":
                trade.term = _term_from_summary(summary.get(trade.symbol))

        return trades

    _POSITION_RE = re.compile(
        r"^([A-Z][A-Z0-9_]{0,11})\s+"
        r"([A-Z][A-Z0-9_ &,.-]+?)\s+"
        r"([-\d,.]+)\s+"
        r"([\d,.]+)\s+"
        r"([\d,.]+)\s*$",
        re.MULTILINE,
    )

    _POSITION_DETAIL_RE = re.compile(
        r"^(?P<symbol>[A-Z0-9_]{1,12}(?:\s+\d{1,2}[A-Z]{3}\d{2}\s+[\d.]+\s+[CP])?)\s+"
        r"(?P<qty>[-\d,.]+)\s+"
        r"(?P<mult>\d+)\s+"
        r"(?P<cost_price>[\d,.]+)\s+"
        r"(?P<cost_basis>[-\d,.]+)\s+"
        r"(?P<close_price>[\d,.]+)\s+"
        r"(?P<val>[-\d,.]+)\s+"
        r"(?P<upl>[-\d,.]+)"
        r"(?:\s+(?P<code>[A-Z;]+))?$",
        re.MULTILINE,
    )

    def _parse_positions(self, text: str, period: str, year: int) -> list[Position]:
        try:
            from ledger_agent.core.audit import audit as _audit
        except Exception:
            _audit = None

        section = _extract_text_section(
            text,
            r"Open Positions",
            r"^(?:Realized|Trades|Dividends|Cash Report|Net Stock Position Summary|Forex Balances)",
        )
        positions: list[Position] = []

        # Try detailed multi-column format first
        detailed_matches = list(self._POSITION_DETAIL_RE.finditer(section))
        if detailed_matches:
            for m in detailed_matches:
                symbol = normalize_instrument(m.group("symbol"))
                try:
                    qty = Decimal(m.group("qty").replace(",", ""))
                    price = Decimal(m.group("close_price").replace(",", ""))
                    market_val = Decimal(m.group("val").replace(",", ""))
                except Exception:
                    continue
                if qty == 0 or market_val == 0:
                    continue
                is_opt = (" C" in symbol or " P" in symbol or bool(re.search(r"\d", symbol)))
                pos_type = PositionType.OPTION if is_opt else PositionType.EQUITY
                pos = Position(
                    account_id="",
                    symbol=symbol,
                    name=symbol,
                    quantity=abs(qty),
                    price_per_unit=price,
                    market_value=market_val,
                    statement_period=period,
                    as_of_date=date(year, int(period[5:7]), 28),
                    position_type=pos_type,
                )
                if _audit:
                    _audit(
                        "parser.position_emitted",
                        institution=self.INSTITUTION,
                        statement_period=period,
                        symbol=symbol,
                        market_value=str(market_val),
                        position_type=pos_type.value,
                    )
                positions.append(pos)
            return positions

        # Fallback to legacy 5-column format
        for m in self._POSITION_RE.finditer(section):
            symbol = normalize_instrument(m.group(1))
            name = m.group(2).strip()
            try:
                qty = Decimal(m.group(3).replace(",", ""))
                price = Decimal(m.group(4).replace(",", ""))
                market_val = Decimal(m.group(5).replace(",", ""))
            except Exception:
                continue
            if qty == 0 or market_val == 0:
                continue
            pos_type = PositionType.OPTION if re.search(r"\d", symbol) else PositionType.EQUITY
            pos = Position(
                account_id="",
                symbol=symbol,
                name=name,
                quantity=abs(qty),
                price_per_unit=price,
                market_value=market_val,
                statement_period=period,
                as_of_date=date(year, int(period[5:7]), 28),
                position_type=pos_type,
            )
            if _audit:
                _audit(
                    "parser.position_emitted",
                    institution=self.INSTITUTION,
                    statement_period=period,
                    symbol=symbol,
                    market_value=str(market_val),
                    position_type=pos_type.value,
                )
            positions.append(pos)
        return positions

    _CASH_TX_RE = re.compile(
        r"^(\d{4}-\d{2}-\d{2})\s+"
        r"(Deposit|Withdrawal|Dividend|Commission|Other)\s+"
        r"([-\d,.]+)\s*$",
        re.MULTILINE | re.IGNORECASE,
    )

    def _parse_cash_transactions(self, text: str, period: str, year: int) -> list[Transaction]:
        # Look for Deposits & Withdrawals section
        idx = text.find("Deposits & Withdrawals")
        header_idx = -1
        while idx != -1:
            if "Date Description Amount" in text[idx:idx + 100]:
                header_idx = idx
                break
            idx = text.find("Deposits & Withdrawals", idx + 1)

        if header_idx != -1:
            start = header_idx
            end_m = re.search(
                r"^\s*(?:Total\s+[-\d,.]+|Trades|Open Positions|Financial Instrument)",
                text[start:],
                re.MULTILINE,
            )
            sec = text[start:start + end_m.start()] if end_m else text[start:start + 2000]
            txns: list[Transaction] = []
            for iso, desc, amt in _cash_rows(sec, text[start + len(sec):]):
                d = self.parse_date(iso)
                if d is None or amt == 0:
                    continue
                desc_lower = desc.lower()
                if "disbursement" in desc_lower or "withdrawal" in desc_lower:
                    txn_type = TransactionType.TRANSFER_OUT
                    is_xfer = True
                    coa_code = "9000"
                    coa_name = "Inter-Account Transfer"
                elif "deposit" in desc_lower or "electronic fund transfer" in desc_lower:
                    txn_type = TransactionType.TRANSFER_IN if amt > 0 else TransactionType.TRANSFER_OUT
                    is_xfer = True
                    coa_code = "9000"
                    coa_name = "Inter-Account Transfer"
                elif "dividend" in desc_lower:
                    txn_type = TransactionType.CREDIT
                    is_xfer = False
                    coa_code = "4030"
                    coa_name = "Dividend Income"
                elif "commission" in desc_lower or "fee" in desc_lower:
                    txn_type = TransactionType.FEE
                    is_xfer = False
                    coa_code = "5080"
                    coa_name = "Bank & Broker Fees"
                else:
                    txn_type = TransactionType.CREDIT if amt > 0 else TransactionType.DEBIT
                    is_xfer = False
                    coa_code = "4090" if amt > 0 else "5090"
                    coa_name = "Other Income" if amt > 0 else "Other Expense"

                txn = Transaction(
                    account_id="",
                    date=d,
                    description=desc,
                    raw_description=f"{iso} {desc}",
                    amount=amt,
                    transaction_type=txn_type,
                    statement_period=period,
                    is_transfer=is_xfer,
                    coa_code=coa_code,
                    coa_name=coa_name,
                )
                # C-04 / D2: disbursement to an owner's own account → 3040 draw
                apply_owner_draw_rule(txn)
                txns.append(txn)
            if txns:
                return txns

        # Fallback to legacy _CASH_TX_RE
        section = _extract_text_section(
            text,
            r"Deposits & Withdrawals|Cash Transactions",
            r"^(?:Trades|Open Positions)",
        )
        legacy_txns: list[Transaction] = []
        for m in self._CASH_TX_RE.finditer(section):
            txn_date = self.parse_date(m.group(1))
            txn_kind = m.group(2).lower()
            try:
                amt = Decimal(m.group(3).replace(",", ""))
            except Exception:
                continue
            if txn_date is None or amt == 0:
                continue

            if "deposit" in txn_kind:
                txn_type = TransactionType.TRANSFER_IN
            elif "withdrawal" in txn_kind:
                txn_type = TransactionType.TRANSFER_OUT
            elif "dividend" in txn_kind:
                txn_type = TransactionType.CREDIT
            elif "commission" in txn_kind:
                txn_type = TransactionType.FEE
            else:
                txn_type = TransactionType.CREDIT if amt > 0 else TransactionType.DEBIT

            legacy_txn = Transaction(
                account_id="",
                date=txn_date,
                description=m.group(2).title(),
                raw_description=m.group(0).strip(),
                amount=amt,
                transaction_type=txn_type,
                statement_period=period,
                is_transfer=("deposit" in txn_kind or "withdrawal" in txn_kind),
            )
            apply_owner_draw_rule(legacy_txn)  # C-04 / D2
            legacy_txns.append(legacy_txn)
        return legacy_txns

    _INTEREST_LINE_RE = re.compile(
        r"(?:^|.*?)\b(?P<date>\d{4}-\d{2}-\d{2})\s+"
        r"(?:USD\s+)?"
        r"(?P<desc>(?:USD\s+)?(?:Credit Interest|Debit Interest|[A-Za-z0-9_]+\s+Managed Securities).*?)"
        r"\s+(?P<amt>[-\d,]+\.\d{2})\s*$",
        re.IGNORECASE,
    )

    def _parse_interest(self, text: str, period: str, year: int) -> list[Transaction]:
        sec = _extract_text_section(
            text,
            r"(?:Interest Accruals\s+)?Interest\s*\n\s*(?:Base Currency Summary\s+)?Date Description Amount",
            r"^(?:Deposits & Withdrawals|Financial Instrument|Stock Yield Enhancement|Net Asset Value|Trades|Open Positions)",
        )
        if not sec:
            sec = _extract_text_section(
                text,
                r"^\s*Interest\s*$",
                r"^(?:Deposits & Withdrawals|Financial Instrument|Stock Yield Enhancement|Net Asset Value|Trades|Open Positions)",
            )

        txns: list[Transaction] = []
        search_text = sec if sec else text
        for line in search_text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("Total "):
                continue
            m = self._INTEREST_LINE_RE.match(stripped)
            if not m:
                continue
            d = self.parse_date(m.group("date"))
            if d is None:
                continue
            desc = m.group("desc").strip()
            try:
                raw_amt = Decimal(m.group("amt").replace(",", ""))
            except Exception:
                continue
            if raw_amt == 0:
                continue

            is_debit = raw_amt < 0 or "debit" in desc.lower()
            if is_debit:
                amt = -abs(raw_amt)
                txn_type = TransactionType.DEBIT
                coa_code = "5030"
                coa_name = "Margin Interest"
            else:
                amt = abs(raw_amt)
                txn_type = TransactionType.CREDIT
                coa_code = "4040"
                coa_name = "Interest Income"

            txns.append(Transaction(
                account_id="",
                date=d,
                description=desc,
                raw_description=stripped,
                amount=amt,
                transaction_type=txn_type,
                statement_period=period,
                coa_code=coa_code,
                coa_name=coa_name,
            ))
        return txns


_CASH_DATE_RE = re.compile(r"(?<![\d-])(\d{4}-\d{2}-\d{2})(?![\d-])")
_MONEY_RE = re.compile(r"(?<![\w.,-])-?\d[\d,]*\.\d{2}(?![\d.,])")


def _money(raw: str) -> Decimal:
    return Decimal(raw.replace(",", ""))


def _cash_rows(section: str, after: str = "") -> list[tuple[str, str, Decimal]]:
    """C-30: (ISO date, description, amount) rows of "Deposits & Withdrawals".

    Statements print this table beside the cash report, and text extraction glues the
    two columns onto one line: "<date> Electronic Fund Transfer 100.00 Interest Paid 5.00".
    The last number then belongs to the neighbour column.  Amounts inside parentheses
    ("(Hold 10.00 of 100.00 Deposit)") are part of the description.  A long description
    wraps around its row: "Adjustment: ... (Hold 10.00 of" / "<date> 10.00" / "Deposit)".

    The first free amount after the date is normally the row's own.  The printed section
    total (first amount on the "Total" line, which opens ``after``) checks it: when the
    first readings do not add up, the other amounts on each line are tried.
    """
    lines = [ln.strip() for ln in section.splitlines()]
    rows: list[tuple[str, list[tuple[str, Decimal]]]] = []  # date, readings (best first)
    for n, line in enumerate(lines):
        m = _CASH_DATE_RE.search(line)
        if not m:
            continue
        tail = line[m.end():]
        # Same length, so offsets still index ``tail``.
        free = re.sub(r"\([^)]*\)", lambda p: " " * len(p.group()), tail)
        amounts = list(_MONEY_RE.finditer(free))
        if not amounts:
            continue
        if "(" in free:  # the description wraps inside its parenthesis: the amount is last
            amounts = [*[a for a in amounts if a.start() < free.index("(")], amounts[-1]]
        readings = []
        for a in dict.fromkeys(amounts):
            desc = tail[:a.start()].strip()
            if not desc:  # wrapped description: the text sits on the lines around the row
                k = re.search(r"(?:Adjustment|Cancellation|Electronic|Disbursement|Deposit"
                              r"|Withdrawal)\b.*$", lines[n - 1] if n else "")
                if not k:
                    continue
                desc = k.group()
            below = lines[n + 1] if n + 1 < len(lines) else ""
            if desc.count("(") > desc.count(")") and ")" in below:
                desc += " " + below[:below.index(")") + 1]
            readings.append((desc, _money(a.group())))
        if readings:
            rows.append((m.group(1), readings))
    picks = [0] * len(rows)
    t = re.match(r"\s*Total\s+(-?[\d,]+\.\d{2})", after)
    if t:
        found = _readings_for_total([[r[1] for r in rr] for _d, rr in rows], _money(t.group(1)))
        if found is None:
            log.warning("cash table rows do not add up to the printed total")
        else:
            picks = found
    return [(d, *rr[k]) for (d, rr), k in zip(rows, picks)]


def _readings_for_total(amounts: list[list[Decimal]], total: Decimal) -> list[int] | None:
    """Which reading of each row makes the column add up; fewest departures from the first."""
    states: dict[Decimal, tuple[int, list[int]]] = {Decimal("0"): (0, [])}
    for options in amounts:
        nxt: dict[Decimal, tuple[int, list[int]]] = {}
        for value, (cost, picks) in states.items():
            for k, amount in enumerate(options):
                key, c = value + amount, cost + (k > 0)
                if key not in nxt or c < nxt[key][0]:
                    nxt[key] = (c, [*picks, k])
        # Bounded work on a garbled page: keep the states closest to the plain reading.
        states = dict(sorted(nxt.items(), key=lambda p: p[1][0])[:5000])
    hit = states.get(total)
    return hit[1] if hit else None


def _extract_text_section(text: str, start_pattern: str, end_pattern: str) -> str:
    sm = re.search(start_pattern, text, re.IGNORECASE | re.MULTILINE)
    if not sm:
        return ""
    start = sm.end()
    em = re.search(end_pattern, text[start:], re.IGNORECASE | re.MULTILINE)
    end = start + em.start() if em else len(text)
    return text[start:end]
