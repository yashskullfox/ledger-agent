"""
parsers/bank_x4_checking.py  –  Bank X4 Business Checking statement parser

Handles Bank X4 Business Essentials / Silver Business Checking PDFs.

Statement layout (char-level reconstruction per line):
  Other Deposits
  DateDescription of TransactionRef NumberAmount
  MmmDDExt Tfr DepositTRN #= <REF>~$X,XXX

  Other Withdrawals
  DateDescription of TransactionRef NumberAmount
  MmmDDInternet Banking PaymentTo Credit Card <acct>~$X,XXX-

Amounts use Bank X4's negative-suffix convention: NN.NN- means debit.
"""
from __future__ import annotations

import collections
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

from ledger_agent.core.intelligence.classifier import TRANSFER_CANDIDATE_TAG
from ledger_agent.core.intelligence.rules.loader import matches_keyword
from ledger_agent.core.models import (
    AccountSnapshot,
    ParsedStatement,
    StatementType,
    Transaction,
    TransactionType,
)
from ledger_agent.core.parsers.base import BaseStatementParser
from ledger_agent.core.parsers.registry import ParserRegistry

try:
    from private.institutions import BANK_X4 as _CFG  # type: ignore
except ImportError:
    _CFG = {"detect": []}

# C-03: wording that names the entity's own counterparty account. A credit-card
# payoff ("Internet Banking Payment To Credit Card <acct>") stays internal on its
# own; a generic "Transfer" / "Tfr" row is only a candidate until its opposite leg
# is found in another account of the entity.
_OWN_ACCOUNT_CUES = ("CREDIT CARD", "INTERNET BANKING PAYMENT")

# C-35 / D17: in this section heading "customer" is the bank's customer, i.e. the account
# holder.  The rows name no payer, so they are the members' own money coming in (3010).
CUSTOMER_DEPOSIT_CODE = "3010"
CUSTOMER_DEPOSIT_NAME = "Members Capital Contributions"

_MONTH_MAP: dict[str, int] = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH_NUM: dict[str, str] = {k: f"{v:02d}" for k, v in _MONTH_MAP.items()}


@ParserRegistry.register
class BankX4CheckingParser(BaseStatementParser):
    """Parser for Bank X4 Business Checking statements."""

    PARSER_ID = "bank_x4_checking"
    INSTITUTION = "Bank X4"
    @classmethod
    def can_parse(cls, text: str) -> bool:
        if not _CFG.get("detect"):
            return False
        upper = text.upper()
        has_inst = all(tok in upper for tok in _CFG["detect"])
        has_checking = "CHECKING" in upper or "BUSINESS ESSENTIALS" in upper
        not_card = (
            "TRIPLE CASH" not in upper
            and "CENTRAL BILL" not in upper
            and "CARDMEMBER" not in upper
        )
        return has_inst and has_checking and not_card

    def parse(self, pdf_path: Path) -> ParsedStatement:
        lines = _extract_lines_by_y(pdf_path)
        full_text = "\n".join(lines)

        period, year = self._extract_period(lines, full_text)
        account_no = self._extract_account_number(lines)
        entity_name = self._extract_entity_name(lines)
        prev_bal, new_bal = self._extract_balances(full_text)

        credits = (
            self._parse_section(lines, year, period, is_debit=False)
            + self._parse_customer_deposits(lines, year, period)
        )
        debits = (
            self._parse_section(lines, year, period, is_debit=True)
            + self._parse_section(lines, year, period, is_debit=True, card=True)
        )

        snapshot = AccountSnapshot(
            account_id="",
            statement_period=period,
            ending_balance=new_bal if new_bal is not None else Decimal("0"),
            beginning_balance=prev_bal,
            total_debits=sum(abs(t.amount) for t in debits),
            total_credits=sum(t.amount for t in credits),
        )

        return ParsedStatement(
            parser_id=self.PARSER_ID,
            statement_type=StatementType.BANK_CHECKING,
            institution=self.INSTITUTION,
            account_number_masked=self.mask_account(account_no),
            statement_period=period,
            entity_name=entity_name,
            transactions=credits + debits,
            snapshot=snapshot,
            raw_text=full_text,
            source_file=str(pdf_path),
        )

    def _extract_period(self, lines: list[str], full_text: str) -> tuple[str, int]:
        m = re.search(
            r"Ending Balance on\s+"
            r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*\d{1,2},?\s*(\d{4})",
            full_text, re.IGNORECASE,
        )
        if m:
            month_num = _MONTH_NUM.get(m.group(1).lower()[:3], "01")
            year = int(m.group(2))
            return f"{year}-{month_num}", year
        for i, line in enumerate(lines):
            if "through" in line.lower():
                for nxt in lines[i + 1: i + 4]:
                    dm = re.search(
                        r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*\d{1,2},?\s*(\d{4})",
                        nxt, re.IGNORECASE,
                    )
                    if dm:
                        month_num = _MONTH_NUM.get(dm.group(1).lower()[:3], "01")
                        year = int(dm.group(2))
                        return f"{year}-{month_num}", year
        return "0000-00", 0

    def _extract_account_number(self, lines: list[str]) -> str:
        for i, line in enumerate(lines):
            if "Account Number" in line:
                for candidate in [line] + lines[i + 1: i + 3]:
                    digits = re.sub(r"\D", "", candidate)
                    if len(digits) >= 8:
                        return digits
        return "0000"

    def _extract_entity_name(self, lines: list[str]) -> str:
        for line in lines:
            stripped = line.strip()
            if re.match(r"^[A-Z][A-Z &,]+(?:LLC|INC|CORP|CO|LTD)$", stripped):
                return stripped
        return "UNKNOWN ENTITY"

    def _extract_balances(self, full_text: str) -> tuple[Decimal | None, Decimal | None]:
        prev = new = None
        m = re.search(r"Beginning Balance on[^$]*\$?([\d,]+\.\d{2})", full_text, re.IGNORECASE)
        if m:
            prev = self.parse_amount(m.group(1))
        m2 = re.search(r"Ending Balance on[^$]*\$?([\d,]+\.\d{2})", full_text, re.IGNORECASE)
        if m2:
            new = self.parse_amount(m2.group(1))
        return prev, new

    _TX_RE = re.compile(
        r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*(\d{1,2})(?!\d)"
        r"(.*?)"
        # amount forms: $1.00  $1.00-  -$1.00  ($1.00)  $ 1.00  1.00  1.00-  (R-13)  # redaction: allow
        # A bare (no-$) amount must have valid thousands grouping and not touch a digit,
        # so a glued reference number + amount stays unparsed instead of mis-read.
        r"(?:[-(]\s*)?(?:\$\s*([\d,]+\.\d{2})|(?<![\d,.])(\d{1,3}(?:,\d{3})*\.\d{2}))"
        r"\s*[-)]?\s*$",
        re.IGNORECASE,
    )

    _CUST_DEP_RE = re.compile(
        r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*(\d{1,2})\s*"
        r"\d{10}\s*"                # fixed 10-digit ref (BANK_X4 ACH deposits)
        r"([\d,]+\.\d{2})\s*$",     # amount, no dollar sign
        re.IGNORECASE,
    )

    _DATE_PREFIX_RE = re.compile(
        r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*\d{1,2}(?!\d)", re.IGNORECASE)
    _ANY_AMOUNT_RE = re.compile(r"\d[\d,]*\.\d{2}")

    @classmethod
    def _wrap_continues(cls, prev: str, cur: str) -> bool:
        """True when ``cur`` is the amount-bearing second line of a wrapped transaction:
        ``prev`` is dated with no amount, ``cur`` is undated, has an amount, is not a total."""
        return bool(cls._DATE_PREFIX_RE.match(prev) and not cls._ANY_AMOUNT_RE.search(prev)
                    and not cls._DATE_PREFIX_RE.match(cur)
                    and cls._ANY_AMOUNT_RE.search(cur)
                    and "total" not in cur.lower()
                    and cls._TX_RE.match(prev.rstrip() + " " + cur.strip()))

    @classmethod
    def _join_wrapped(cls, lines: list[str]) -> list[str]:
        out: list[str] = []
        skip = False
        for i, ln in enumerate(lines):
            if skip:
                skip = False
                continue
            if i + 1 < len(lines) and cls._wrap_continues(ln, lines[i + 1]):
                out.append(ln.rstrip() + " " + lines[i + 1].strip())
                skip = True
            else:
                out.append(ln)
        return out

    def _parse_section(self, lines: list[str], year: int, period: str,
                       is_debit: bool, card: bool = False) -> list[Transaction]:
        if card:
            start_pat = r"^Card Withdrawals\s*$"
            end_pat = r"^Total Card Withdrawals"
        elif is_debit:
            start_pat = r"^Other Withdrawals\s*$"
            end_pat = r"^Total Other Withdrawals"
        else:
            start_pat = r"^Other Deposits\s*$"
            end_pat = r"^Total Other Deposits"

        section_lines = self._join_wrapped(_slice_section(lines, start_pat, end_pat))
        txns: list[Transaction] = []

        for line in section_lines:
            m = self._TX_RE.match(line)
            if not m:
                continue
            month_int = _MONTH_MAP.get(m.group(1).lower()[:3], 1)
            day = int(m.group(2))
            desc_raw = m.group(3).strip()
            amt_str = m.group(4) or m.group(5)
            try:
                txn_date = date(year, month_int, day)
            except ValueError:
                continue
            amt = self.parse_amount(amt_str)
            if amt is None:
                continue
            desc = _clean_bank_x4_desc(desc_raw) if desc_raw else ("Ext Tfr Deposit" if not is_debit else "Withdrawal")
            txn_type = _classify(desc, is_debit)
            is_rail = txn_type in (TransactionType.TRANSFER_IN, TransactionType.TRANSFER_OUT)
            internal = is_rail and _is_internal(desc)
            txns.append(Transaction(
                account_id="",
                date=txn_date,
                description=desc,
                raw_description=desc_raw,
                amount=-abs(amt) if is_debit else abs(amt),
                transaction_type=txn_type,
                statement_period=period,
                is_transfer=internal,
                tags=[TRANSFER_CANDIDATE_TAG] if is_rail and not internal else [],
            ))
        return txns

    def _parse_customer_deposits(self, lines: list[str], year: int,
                                 period: str) -> list[Transaction]:
        """Parse the 'Customer Deposits' section — ACH deposits without descriptions.

        BANK_X4 Business Checking statements use this section for direct ACH deposits.
        The line format is: MmmDD<10-digit-ref><amount> (no $ sign, no description).

        C-35 / D17: pre-coded as members' capital contributions (deterministic; the
        classifier skips pre-coded rows).  A deposit that names its payer is not in
        this form and goes through the normal rules.
        """
        section = _slice_section(lines, r"^Customer Deposits\s*$",
                                 r"^Total Customer Deposits")
        txns: list[Transaction] = []
        for line in section:
            m = self._CUST_DEP_RE.match(line)
            if not m:
                continue
            month_int = _MONTH_MAP.get(m.group(1).lower()[:3], 1)
            day = int(m.group(2))
            amt_str = m.group(3)
            try:
                txn_date = date(year, month_int, day)
            except ValueError:
                continue
            amt = self.parse_amount(amt_str)
            if amt is None:
                continue
            txns.append(Transaction(
                account_id="",
                date=txn_date,
                description="Customer Deposit",
                raw_description=line.strip(),
                amount=abs(amt),
                transaction_type=TransactionType.CREDIT,
                statement_period=period,
                coa_code=CUSTOMER_DEPOSIT_CODE,
                coa_name=CUSTOMER_DEPOSIT_NAME,
                is_transfer=False,
            ))
        return txns


_GAP_FACTOR = 0.5  # insert a space when the gap exceeds half the previous char's width


def _join_chars(chars: list[dict]) -> str:
    """Join one row of PDF chars left to right.

    Text is concatenated as-is (dates such as ``Jun05`` stay glued) except for one
    boundary: digit followed by a digit, ``$``, ``(`` or ``-`` after a horizontal gap larger
    than ``_GAP_FACTOR`` x the previous char's width gets ONE space, so a reference number
    and the amount in the next column do not fuse (R-13)."""
    out: list[str] = []
    prev = None
    for ch in sorted(chars, key=lambda c: c["x0"]):
        text = ch["text"]
        if (prev is not None and prev["text"][-1:].isdigit()
                and (text[:1].isdigit() or text[:1] in ("$", "(", "-"))
                and ch["x0"] - prev["x1"] > _GAP_FACTOR * (prev["x1"] - prev["x0"])):
            out.append(" ")
        out.append(text)
        prev = ch
    return "".join(out)


def _extract_lines_by_y(pdf_path: Path) -> list[str]:
    """Reconstruct text lines by grouping PDF chars sharing the same vertical position."""
    import pdfplumber
    lines: list[str] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page in pdf.pages:
            rows: dict = collections.defaultdict(list)
            for c in page.chars:
                rows[round(c["top"])].append(c)
            for y in sorted(rows):
                line = _join_chars(rows[y])
                if line.strip():
                    lines.append(line.strip())
    return lines


def _slice_section(lines: list[str], start_pat: str, end_pat: str) -> list[str]:
    """Return lines between the first match of start_pat and end_pat."""
    in_section = False
    result: list[str] = []
    for line in lines:
        if not in_section and re.search(start_pat, line, re.IGNORECASE):
            in_section = True
            continue
        if in_section:
            if re.search(end_pat, line, re.IGNORECASE):
                break
            result.append(line)
    return result


def _clean_bank_x4_desc(raw: str) -> str:
    cleaned = re.sub(r"\s*TRN\s*#=\s*\S+", "", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _is_internal(desc: str) -> bool:
    """C-03: a transfer row is internal on its own only with an own-account cue
    (private ``intra_xfer_keywords`` if configured, or a card-payoff phrase)."""
    up = desc.upper()
    kw = _CFG.get("intra_xfer_keywords", []) or []
    return matches_keyword(desc, kw) or any(c in up for c in _OWN_ACCOUNT_CUES)


def _classify(desc: str, is_debit: bool) -> TransactionType:
    up = desc.upper()
    if "EXT TFR DEPOSIT" in up or "EXTERNAL TFR" in up or "EXT TFR" in up:
        return TransactionType.CREDIT
    if any(kw in up for kw in ("TRANSFER", "TFR", "CREDIT CARD", "INTERNET BANKING PAYMENT")):
        return TransactionType.TRANSFER_OUT if is_debit else TransactionType.TRANSFER_IN
    if "IRS" in up or "TAX" in up:
        return TransactionType.TAX
    if "FEE" in up or "SERVICE CHARGE" in up:
        return TransactionType.FEE
    return TransactionType.DEBIT if is_debit else TransactionType.CREDIT
