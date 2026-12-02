"""Pure reservation and settlement policy, used inside the caller's transaction."""
from dataclasses import dataclass
from .primitives import Conflict


@dataclass(frozen=True)
class Reservation:
    tokens: int
    cost: float
    input_price: float | None
    output_price: float | None
    extended: bool


class BudgetLedger:
    def reserve(self,budget,input_tokens,output_tokens,thinking_tokens,profile):
        tokens=input_tokens+output_tokens+thinking_tokens
        price_in,price_out=profile.get("input_price"),profile.get("output_price")
        priced=price_in is not None and price_out is not None
        cost=(input_tokens*price_in+(output_tokens+thinking_tokens)*price_out)/1000000 if priced else 0
        if budget.get("hard_cost") is not None and not priced:
            raise Conflict("费用预算需要两个模型配置完整单价")
        if ((budget.get("hard_calls") is not None and budget["calls"]+1>budget["hard_calls"]) or
            (budget.get("hard_tokens") is not None and budget["tokens"]+tokens>budget["hard_tokens"]) or
            (budget.get("hard_cost") is not None and budget["cost"]+cost>budget["hard_cost"])):
            raise Conflict("达到预算硬上限；当前内容已保存，可调整预算后恢复")
        budget["calls"]+=1
        budget["tokens"]+=tokens
        budget["cost"]+=cost
        extended=budget["calls"]>budget["base_calls"] or budget["tokens"]>budget["base_tokens"]
        if extended:
            calls=max(budget["base_calls"],budget["calls"]+3)
            budget["base_calls"]=min(budget["hard_calls"],calls) if budget.get("hard_calls") is not None else calls
            token_base=max(budget["base_tokens"],budget["tokens"])
            budget["base_tokens"]=min(budget["hard_tokens"],token_base) if budget.get("hard_tokens") is not None else token_base
        return Reservation(tokens,cost,price_in,price_out,extended)

    def settle(self,budget,reservation,usage):
        actual=usage.get("total_tokens")
        budget["tokens"]+=(actual if actual is not None else reservation.tokens)-reservation.tokens
        cost=reservation.cost
        if actual is not None and reservation.input_price is not None and reservation.output_price is not None:
            cost=(usage.get("prompt_tokens",0)*reservation.input_price+
                  usage.get("completion_tokens",0)*reservation.output_price)/1000000
        budget["cost"]+=cost-reservation.cost
