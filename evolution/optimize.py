"""Bounded text-only GEPA search. Candidate instructions never run as code."""
import json
import os
import re
from http.client import HTTPConnection

from gepa.optimize_anything import EngineConfig, GEPAConfig, ReflectionConfig, TrackingConfig, optimize_anything
from gepa.utils.stop_condition import NoImprovementStopper


class Silent:
    # MCP reserves stdout for its protocol.
    def log(self, *args, **kwargs):
        pass


class Gateway:
    def __init__(self, calls, tokens):
        endpoint = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/v1/?", os.environ["HARNESS_BASE_URL"])
        if not endpoint:
            raise ValueError("Нужен локальный шлюз модели")
        self.port = int(endpoint[1])
        self.call_limit = calls
        self.token_limit = tokens
        self.calls = 0
        self.tokens = 0

    def __call__(self, prompt):
        messages = [{"role": "user", "content": prompt}] if isinstance(prompt, str) else prompt
        data = json.dumps({"messages": messages, "model": os.environ["HARNESS_MODEL"],
                           "max_tokens": 1024, "temperature": 0}, ensure_ascii=False).encode()
        # Reserve UTF-8 input bytes and the entire possible completion before dispatch.
        reserve = len(data) + 1024
        if self.calls >= self.call_limit or self.tokens + reserve > self.token_limit:
            raise ValueError("Исчерпан бюджет GEPA. Исходная версия сохранена.")
        self.calls += 1
        self.tokens += reserve
        conn = HTTPConnection("127.0.0.1", self.port, timeout=125)
        try:
            conn.request("POST", "/v1/chat/completions", body=data, headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + os.environ["HARNESS_TOKEN"],
            })
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"Шлюз модели вернул HTTP {response.status}")
            item = json.load(response)
            actual = (item.get("usage") or {}).get("total_tokens", 0)
            if isinstance(actual, int) and actual > 0:
                self.tokens += actual - reserve
            if self.tokens > self.token_limit:
                raise ValueError("Модель превысила бюджет токенов")
            return item["choices"][0]["message"]["content"]
        finally:
            conn.close()


def score(output, example):
    answer = output.casefold()
    checks = [(key, word, (word.casefold() in answer) == (key == "contains"))
              for key in ("contains", "excludes") for word in example.get(key, [])]
    if "equals" in example:
        checks.append(("equals", example["equals"], output.strip() == example["equals"].strip()))
    if not checks:
        raise ValueError("Задайте проверки contains, excludes или equals")
    failed = [f"{key} {word}" for key, word, ok in checks if not ok]
    return 1 - len(failed) / len(checks), {"output": output, "failed": failed}


def optimize(seed, train, holdout, calls, tokens):
    if set(x["prompt"] for x in train) & set(x["prompt"] for x in holdout):
        raise ValueError("Отложенные примеры должны отличаться от обучающих")
    for example in train + holdout:
        score("", example)

    # A full round costs two minibatch evaluations, a reflection and at most
    # one train pass. Keep the final two holdout passes outside the search.
    rounds = (calls - len(train) - 2*len(holdout)) // (len(train) + 3)
    if rounds < 1:
        raise ValueError("Для такого набора недостаточно вызовов модели")
    model = Gateway(calls, tokens)

    def evaluate(candidate, example):
        output = model([{"role": "system", "content": candidate},
                        {"role": "user", "content": example["prompt"]}])
        return score(output, example)

    config = GEPAConfig(
        engine=EngineConfig(max_candidate_proposals=rounds, parallel=False, max_workers=1),
        reflection=ReflectionConfig(reflection_lm=model, reflection_minibatch_size=1),
        tracking=TrackingConfig(logger=Silent()),
        stop_callbacks=[NoImprovementStopper(3)],
    )
    result = optimize_anything(
        seed, evaluator=evaluate, dataset=train, valset=train, config=config,
        objective="Improve task success. Preserve business rules. Return instructions only, in the original language.",
    )
    candidate = result.best_candidate
    baseline = [evaluate(seed, ex) for ex in holdout]
    proposed = baseline if candidate == seed else [evaluate(candidate, ex) for ex in holdout]
    before = [value for value, info in baseline]
    after = [value for value, info in proposed]
    # An aggregate improvement may conceal a newly broken business rule.
    accepted = sum(after) > sum(before) and all(
        set(new["failed"]) <= set(old["failed"])
        for (_, new), (_, old) in zip(proposed, baseline)
    )
    return (candidate if accepted else seed), {
        "accepted": accepted, "train_baseline": result.val_aggregate_scores[0],
        "train_best": result.val_aggregate_scores[result.best_idx],
        "holdout_baseline": before, "holdout_candidate": after,
        "calls": model.calls, "tokens_or_reserved_estimate": model.tokens,
        "max_calls": calls, "max_tokens": tokens,
    }
