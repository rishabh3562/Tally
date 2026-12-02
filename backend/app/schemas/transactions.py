"""Transaction schemas."""

import datetime as _dt
from pydantic import BaseModel, Field
from datetime import date, datetime
from typing import Literal, Optional


class TransactionOut(BaseModel):
    """Schema for transaction response."""
    id: str
    user_id: str
    account_id: str
    date: date
    amount: float
    currency: str
    raw_merchant: Optional[str]
    merchant_id: Optional[str]
    category_id: Optional[str]
    memo: Optional[str]
    is_transfer: bool
    confidence_score: float
    created_at: datetime

    class Config:
        from_attributes = True


class TransactionFilters(BaseModel):
    """Schema for transaction query filters."""
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    category_id: Optional[str] = None
    merchant_id: Optional[str] = None
    page: int = 1
    limit: int = 50


class CategoryPatchRequest(BaseModel):
    """Schema for updating transaction category."""
    category_id: str
    merchant_correction: Optional[bool] = False


class AssignMerchantRequest(BaseModel):
    """Assign a category to every transaction of a given raw merchant.

    Used by the triage screen: labelling a merchant once applies to all of its
    existing rows and is remembered (``learning_records``) for future imports.
    """
    raw_merchant: str
    category_id: str


class ManualTransactionCreate(BaseModel):
    """A payment no statement has (cash rent, a cash repayment). ``amount`` is
    always positive; ``direction`` says which way the money went."""
    date: _dt.date
    amount: float = Field(gt=0, le=1e9)
    direction: Literal["out", "in"] = "out"
    description: str = Field(min_length=1, max_length=120)
    category_id: Optional[str] = None
    account_id: Optional[str] = None
    counterparty_id: Optional[str] = None
    note: Optional[str] = Field(default=None, max_length=500)


class TransactionPatch(BaseModel):
    note: Optional[str] = Field(default=None, max_length=500)
    date: Optional[_dt.date] = None
    amount: Optional[float] = Field(default=None, gt=0, le=1e9)
    description: Optional[str] = Field(default=None, max_length=120)
