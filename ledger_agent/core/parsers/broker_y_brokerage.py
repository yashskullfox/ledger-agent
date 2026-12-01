"""
parsers/broker_y_brokerage.py  –  Broker Y brokerage statement parser
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from ledger_agent.core.exceptions import ParserGap
from ledger_agent.core.intelligence.owner_draws import apply_owner_draw_rule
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

try:
    from private.institutions import BROKER_Y as _CFG  # type: ignore
except ImportError:
    _CFG = {"detect": [], "intra_xfer_keywords": []}

try:
    from private.institutions import BANK_X as _BANK_X_CFG  # type: ignore
except ImportError:
    _BANK_X_CFG = {"detect": []}


_CONT_STOP_RE = re.compile(r"^\s*(?:\d{2}/\d{2}\b|Total\b)", re.IGNORECASE)


def _continuation(text: str, pos: int, max_lines: int = 2) -> str:
    """Wrapped description lines after a matched withdrawal row (e.g. a masked
    destination account on the next line). Stops at the next dated row or a Total."""
    out: list[str] = []
    for line in text[pos:].lstrip("\r\n").splitlines()[:max_lines]:
        if not line.strip() or _CONT_STOP_RE.match(line):
            break
        out.append(line.strip())
    return " ".join(out)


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


@ParserRegistry.register
class BrokerYBrokerageParser(BaseStatementParser):
    PARSER_ID = "broker_y_brokerage"
    INSTITUTION = "Broker Y"

    @classmethod
    def can_parse(cls, text: str) -> bool:
        if not _CFG.get("detect"):
            return False
        upper = text.upper()
        return all(tok in upper for tok in _CFG["detect"])

    def parse(self, pdf_path: Path) -> ParsedStatement:
        raw_text = self.extract_text(pdf_path)
        period, year = self._extract_period(raw_text)
        account_no = self._extract_account_number(raw_text)
        entity_name = self._extract_entity_name(raw_text)

        snapshot = self._parse_summary(raw_text, period)
        positions = self._parse_holdings(raw_text, period, year)
        txns = self._parse_deposits(raw_text, period, year)
        txns += self._parse_withdrawals(raw_text, period, year)
        txns += self._parse_margin_interest(raw_text, period, year)
        txns += self._parse_dividends(raw_text, period, year)
        trades = self._parse_trades(raw_text, period, year)

        for t in trades:
            code, name, tags = _trade_coding(t.term, t.gain_loss, t.symbol)
            txns.append(Transaction(
                account_id="",
                date=t.settlement_date or date(int(period[:4]), int(period[5:7]), 1),
                description=f"{'GAIN' if t.gain_loss >= 0 else 'LOSS'} – {t.symbol}: {t.description}",
                raw_description=t.description,
                amount=t.gain_loss,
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
            r"(\w+ \d{1,2}, (\d{4}))\s*[-–]\s*(\w+ \d{1,2}, \d{4})",
            text,
        )
        if m:
            from dateutil import parser as _dp
            try:
                d = _dp.parse(m.group(3))
                return self.period_from_date(d.date()), d.year
            except Exception:
                pass
        m2 = re.search(r"(\w+)\s+\d{1,2},\s+(\d{4})", text)
        if m2:
            from dateutil import parser as _dp
            try:
                d = _dp.parse(m2.group(0))
                return self.period_from_date(d.date()), d.year
            except Exception:
                pass
        return "0000-00", 0

    def _extract_account_number(self, text: str) -> str:
        m = re.search(r"Z\d{2}-\d{6}", text)
        if m:
            return m.group(0).replace("-", "")
        m2 = re.search(r"Account\s+(?:Number|#)[:\s]+([A-Z0-9\-]{5,})", text)
        if m2:
            return re.sub(r"\D", "", m2.group(1))
        return "0000"

    def _extract_entity_name(self, text: str) -> str:
        for line in text.splitlines():
            line = line.strip()
            if re.match(r"^[A-Z][A-Z &]+LLC$", line):
                return line
        return "UNKNOWN ENTITY"

    def _parse_summary(self, text: str, period: str) -> AccountSnapshot:
        def _find(pattern: str) -> Decimal | None:
            m = re.search(pattern, text, re.IGNORECASE)
            return self.parse_amount(m.group(1)) if m else None

        ending_nav = (
                _find(r"Ending Net Account Value[^$\d]*\$?([\d,]+\.\d{2})")
                or _find(r"Ending Account(?:\s+Net)?\s+Value[^$\d]*\$?([\d,]+\.\d{2})")
        )
        beginning_nav = (
                _find(r"Beginning Net Account Value[^$\d]*\$?([\d,]+\.\d{2})")
                or _find(r"Beginning Account(?:\s+Net)?\s+Value[^$\d]*\$?([\d,]+\.\d{2})")
        )
        withdrawals = _find(r"Withdrawals\s+[-–]?\$?([\d,]+\.\d{2})")
        margin_bal = _find(r"Margin balance\s+[-–]?\$?([\d,]+\.\d{2})")
        gross_market = _find(r"Market Value of Holdings\s+\$?([\d,]+\.\d{2})") or ending_nav
        realised = _find(r"Net\s+(?:Short-term\s+)?Gain[/\\]Loss\s+\$?([\d,]+\.\d{2})")

        try:
            from ledger_agent.core.audit import audit as _audit
        except Exception:
            _audit = None

        _absent = []
        if gross_market is None:
            if _audit:
                _audit("parser.field_absent",
                       institution=self.INSTITUTION,
                       statement_period=period,
                       field="gross_asset_value",
                       reason="Market Value of Holdings pattern not found")
            _absent.append("gross_asset_value")

        if margin_bal is None and re.search(r"\bMargin\b", text, re.IGNORECASE):
            if _audit:
                _audit("parser.field_absent",
                       institution=self.INSTITUTION,
                       statement_period=period,
                       field="margin_balance",
                       reason="Margin balance pattern not found in margin account statement")
            _absent.append("margin_balance")

        if ending_nav is None:
            if _audit:
                _audit("parser.field_absent",
                       institution=self.INSTITUTION,
                       statement_period=period,
                       field="ending_balance",
                       reason="Ending Net/Account Value pattern not found")
            _absent.append("ending_balance")

        if "ending_balance" in _absent:
            if _audit:
                _audit("parser.gap",
                       institution=self.INSTITUTION,
                       statement_period=period,
                       missing_fields=_absent)
            raise ParserGap(
                institution=self.INSTITUTION,
                statement_period=period,
                missing_fields=_absent,
            )

        return AccountSnapshot(
            account_id="",
            statement_period=period,
            ending_balance=ending_nav or Decimal("0"),
            beginning_balance=beginning_nav,
            gross_asset_value=gross_market,
            margin_balance=-(margin_bal) if margin_bal and margin_bal > 0 else margin_bal,
            total_withdrawals=withdrawals,
            realised_gain_loss=realised,
        )

    _HOLDING_RE = re.compile(
        r"M?\s*([A-Z][A-Z0-9 &.,]+?)\s*\(([A-Z]+)\)\s+"
        r"(?:unavailable|\$?[\d,]+\.\d{2})\s+"
        r"([\d,]+\.\d{3})\s+"
        r"\$?([\d,]+\.\d{4})\s+"
        r"\$?([\d,]+\.\d{2})\s+"
        r"\$?([\d,]+\.\d{2})\s+"
        r"(-?\$?[\d,]+\.\d{2}|-)",
        re.MULTILINE,
    )

    def _parse_holdings(self, text: str, period: str, year: int) -> list[Position]:
        try:
            from ledger_agent.core.audit import audit as _audit
        except Exception:
            _audit = None

        positions = []
        for m in self._HOLDING_RE.finditer(text):
            name, symbol = m.group(1).strip(), normalize_instrument(m.group(2))
            qty = self.parse_amount(m.group(3))
            price = self.parse_amount(m.group(4))
            mv = self.parse_amount(m.group(5))
            cb = self.parse_amount(m.group(6))
            ugl = self.parse_amount(m.group(7))
            if qty and price and mv:
                pos = Position(
                    account_id="",
                    symbol=symbol,
                    name=name,
                    quantity=abs(qty),
                    price_per_unit=abs(price),
                    market_value=abs(mv),
                    statement_period=period,
                    cost_basis=abs(cb) if cb else None,
                    unrealized_gain_loss=ugl,
                    is_margin=True,
                    as_of_date=date(year, int(period[5:7]), 28),
                    position_type=PositionType.EQUITY,
                )
                if _audit:
                    _audit(
                        "parser.position_emitted",
                        institution=self.INSTITUTION,
                        statement_period=period,
                        symbol=symbol,
                        market_value=str(mv),
                        position_type=PositionType.EQUITY.value,
                    )
                positions.append(pos)
        return positions

    _SOLD_LINE_RE = re.compile(
        r"^s\s*(\d{2}/\d{2})\s+(.+?)\s+(?:[A-Z0-9]{9}\s+)?You\s+Sold",
        re.IGNORECASE,
    )
    _GL_RE = re.compile(
        r"(Short|Long)-term\s+(gain|loss):\s+\$?([\d,]+\.\d{2})",
        re.IGNORECASE,
    )

    def _add_gl(self, by_term: dict[str, Decimal], gl_m: re.Match) -> None:
        """Add one "<Term>-term gain|loss: $X" label to the per-term running total."""
        term = gl_m.group(1).lower()
        gl_val = self.parse_amount(gl_m.group(3)) or Decimal("0")
        signed = gl_val if gl_m.group(2).lower() == "gain" else -gl_val
        by_term[term] = by_term.get(term, Decimal("0")) + signed

    def _parse_trades(self, text: str, period: str, year: int) -> list[RealisedTrade]:
        trades: list[RealisedTrade] = []
        lines = text.splitlines()

        for i, raw_line in enumerate(lines):
            line = raw_line.strip()
            m = self._SOLD_LINE_RE.match(line)
            if not m:
                continue

            raw_date = m.group(1)
            desc_raw = m.group(2).strip()
            d = self.parse_date(raw_date, year)
            if not d:
                continue

            # C-02: the statement states the term on each label ("Short-term gain:",
            # "Long-term loss:").  One sale can carry both; book each term separately.
            by_term: dict[str, Decimal] = {}

            suffix = line[m.end():]
            inline_found = False
            for gl_m in self._GL_RE.finditer(suffix):
                self._add_gl(by_term, gl_m)
                inline_found = True

            if not inline_found:
                for j in range(1, 4):
                    if i + j >= len(lines):
                        break
                    next_line = lines[i + j].strip()
                    if self._SOLD_LINE_RE.match(next_line):
                        break
                    gl_m = self._GL_RE.search(next_line)
                    if gl_m:
                        self._add_gl(by_term, gl_m)

            first_word = desc_raw.split()[0] if desc_raw else "UNKNWN"
            symbol = normalize_instrument(desc_raw)  # C-18: option ticker if an option
            if symbol == " ".join(desc_raw.split()):
                symbol = first_word[:6].upper()

            for term, net_gl in by_term.items():
                if net_gl == 0:
                    continue
                trades.append(RealisedTrade(
                    account_id="",
                    statement_period=period,
                    symbol=symbol,
                    description=desc_raw[:120],
                    gain_loss=net_gl,
                    term=term,
                    settlement_date=d,
                ))

        return trades

    def _parse_deposits(self, text: str, period: str, year: int) -> list[Transaction]:
        def _extract_sec(txt: str, start_pat: str, end_pat: str) -> str:
            sm = re.search(start_pat, txt, re.IGNORECASE | re.MULTILINE)
            if not sm:
                return ""
            start = sm.end()
            em = re.search(end_pat, txt[start:], re.IGNORECASE | re.MULTILINE)
            end = start + em.start() if em else len(txt)
            return txt[start:end]

        txns = []
        line_re = re.compile(
            r"^(\d{2}/\d{2})\s+(.+?)\s+[-–\s]*\$?([\d,]+\.\d{2})\s*$",
            re.MULTILINE,
        )

        sec_dep = _extract_sec(text, r"Deposits\s*\n\s*(?:Date|Reference)", r"Total Deposits")
        sec_ex = _extract_sec(text, r"Exchanges In\s*\n.*?Date Security Name", r"Total Exchanges In")
        if not sec_ex:
            sec_ex = _extract_sec(text, r"Exchanges In\s*\n\s*Symbol/", r"Total Exchanges In")

        for sec in [sec_dep, sec_ex]:
            if not sec:
                continue
            for m in line_re.finditer(sec):
                d = self.parse_date(m.group(1), year)
                desc = m.group(2).strip()
                amt = self.parse_amount(m.group(3))
                if not d or not amt or amt == 0:
                    continue
                is_xfer = bool(
                    re.search(
                        r"\b(?:Eft|Transfer|Transferred|Money Line|Wire|Deposit Received)\b",
                        desc,
                        re.IGNORECASE,
                    )
                )
                txns.append(Transaction(
                    account_id="",
                    date=d,
                    description=desc,
                    raw_description=m.group(0).strip(),
                    amount=abs(amt),
                    transaction_type=TransactionType.TRANSFER_IN if is_xfer else TransactionType.CREDIT,
                    statement_period=period,
                    is_transfer=is_xfer,
                    coa_code="9000" if is_xfer else "4090",
                    coa_name="Inter-Account Transfer" if is_xfer else "Other Income",
                ))
        return txns

    @classmethod
    def _build_withdrawal_re(cls) -> re.Pattern | None:
        """
        Build the cross-institution-transfer regex at runtime from the private
        config. The withdrawal line in a Broker Y statement references the
        receiving bank's name (Bank X) verbatim; that name is private so we
        compose the regex from BANK_X['detect'] tokens.
        """
        tokens = _BANK_X_CFG.get("detect") or []
        if not tokens:
            return None
        # Join tokens with whitespace tolerance to form the bank-name segment.
        bank_name_pat = r"\s+".join(re.escape(t) for t in tokens)
        return re.compile(
            r"(\d{2}/\d{2})\s+Money Line Paid\s+EFT FUNDS PAID\s+\S+\s+/WEB"
            r"(?:\s+" + bank_name_pat + r"[^-\d]*-([\d,]+\.\d{2})|[^-\d]*-([\d,]+\.\d{2})\s+" + bank_name_pat + r")",
            re.IGNORECASE,
        )

    def _parse_withdrawals(self, text: str, period: str, year: int) -> list[Transaction]:
        def _extract_sec(txt: str, start_pat: str, end_pat: str) -> str:
            sm = re.search(start_pat, txt, re.IGNORECASE | re.MULTILINE)
            if not sm:
                return ""
            start = sm.end()
            em = re.search(end_pat, txt[start:], re.IGNORECASE | re.MULTILINE)
            end = start + em.start() if em else len(txt)
            return txt[start:end]

        txns = []
        regex = self._build_withdrawal_re()
        if regex:
            for m in regex.finditer(text):
                d = self.parse_date(m.group(1), year)
                amt_str = m.group(2) or m.group(3)
                amt = self.parse_amount(amt_str) if amt_str else None
                if d and amt:
                    txn = Transaction(
                        account_id="",
                        date=d,
                        description="Transfer Out – Bank X",
                        raw_description=m.group(0).strip(),
                        amount=-abs(amt),
                        transaction_type=TransactionType.TRANSFER_OUT,
                        statement_period=period,
                        is_transfer=True,
                        coa_code="9000",
                        coa_name="Inter-Account Transfer",
                    )
                    # C-04 / D2: transfer to an owner's own account → 3040 draw
                    apply_owner_draw_rule(txn, context=_continuation(text, m.end()))
                    txns.append(txn)
        if txns:
            return txns

        line_re = re.compile(
            r"^(\d{2}/\d{2})\s+(.+?)\s+[-–\s]*-\$?([\d,]+\.\d{2})\s*$",
            re.MULTILINE,
        )
        sec_w = _extract_sec(text, r"Withdrawals\s*\n\s*(?:Date|Reference)", r"Total Withdrawals")
        sec_ex = _extract_sec(text, r"Exchanges Out\s*\n.*?Date Security Name", r"Total Exchanges Out")
        if not sec_ex:
            sec_ex = _extract_sec(text, r"Exchanges Out\s*\n\s*Symbol/", r"Total Exchanges Out")

        for sec in [sec_w, sec_ex]:
            if not sec:
                continue
            for m in line_re.finditer(sec):
                d = self.parse_date(m.group(1), year)
                desc = m.group(2).strip()
                amt = self.parse_amount(m.group(3))
                if not d or not amt or amt == 0:
                    continue
                is_xfer = bool(
                    re.search(
                        r"\b(?:Eft|Transfer|Transferred|Money Line|Wire|Deposit Received)\b",
                        desc,
                        re.IGNORECASE,
                    )
                )
                txn = Transaction(
                    account_id="",
                    date=d,
                    description=desc,
                    raw_description=m.group(0).strip(),
                    amount=-abs(amt),
                    transaction_type=TransactionType.TRANSFER_OUT if is_xfer else TransactionType.DEBIT,
                    statement_period=period,
                    is_transfer=is_xfer,
                    coa_code="9000" if is_xfer else "5080",
                    coa_name="Inter-Account Transfer" if is_xfer else "Bank & Broker Fees",
                )
                # C-04 / D2: transfer to an owner's own account → 3040 draw
                apply_owner_draw_rule(txn, context=_continuation(sec, m.end()))
                txns.append(txn)
        return txns

    _MARGIN_RE = re.compile(
        r"(\d{2}/\d{2}-\d{2}/\d{2})\s+"
        r"[\d,]+\s+[\d.]+%\s+[\d,]+\s+"
        r"-\$?([\d,]+\.\d{2})",
        re.IGNORECASE,
    )

    def _parse_margin_interest(self, text: str, period: str, year: int) -> list[Transaction]:
        txns = []
        for m in self._MARGIN_RE.finditer(text):
            amt = self.parse_amount(m.group(2))
            if amt:
                mo = int(period[5:7])
                import calendar
                last_day = calendar.monthrange(year, mo)[1]
                d = date(year, mo, last_day)
                txns.append(Transaction(
                    account_id="",
                    date=d,
                    description="Margin Interest Expense",
                    raw_description=m.group(0),
                    amount=-abs(amt),
                    transaction_type=TransactionType.MARGIN_INTEREST,
                    statement_period=period,
                    coa_code="5030",
                    coa_name="Margin Interest Expense",
                ))
        return txns

    _DIVIDEND_RE = re.compile(
        r"(\d{2}/\d{2})\s+(.+?)\s+[A-Z0-9]{9}\s+Dividend Received\s+"
        r"[-\s]*\$?([\d,]+\.\d{2})",
        re.IGNORECASE,
    )

    def _parse_dividends(self, text: str, period: str, year: int) -> list[Transaction]:
        start_m = re.search(r"Dividends,\s*Interest\s*&\s*Other\s*Income", text, re.IGNORECASE)
        end_m = re.search(r"Total\s+Dividends", text, re.IGNORECASE)
        if not start_m:
            return []
        search_text = text[start_m.start(): end_m.end() if end_m else len(text)]

        txns = []
        for m in self._DIVIDEND_RE.finditer(search_text):
            d = self.parse_date(m.group(1), year)
            raw_sec = m.group(2).strip()
            amt = self.parse_amount(m.group(3))
            if d and amt and amt > 0:
                txns.append(Transaction(
                    account_id="",
                    date=d,
                    description=f"Dividend – {raw_sec[:50]}",
                    raw_description=m.group(0),
                    amount=abs(amt),
                    transaction_type=TransactionType.CREDIT,
                    statement_period=period,
                    coa_code="4021",
                    coa_name="Dividend Income",
                ))
        return txns
