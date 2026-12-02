from __future__ import annotations
import os
import re
from urllib.parse import urlsplit
from .primitives import Conflict, encode
from .model_format import tokens, message_tokens, reasoning_allowance, structured_loop
from .request_stream import bounded_stream
SKILLS = ("fanqie-hit-short-story", "fanqie-short-story", "story-fanqie-compliance")
REVIEW_TEMPERATURE = 0.2


def chat_sampling_options(profile, task):
    if profile["model"] == "gpt-6.2-sol" and urlsplit(profile["base_url"]).hostname == "api.openai.com":
        return {"reasoning_effort": "low", "service_tier": "default"}
    review_task = task.endswith("_critic") or task in {
        "extract", "review", "compliance", "pov_review", "scene_select", "repair_check",
        "manuscript_audit", "issue_adjudicate", "history_adjudicate", "dependency_review",
        "verification_adjudicate",
    }
    return {"temperature": REVIEW_TEMPERATURE if review_task else 0.6}


class ModelTransport:
    def request(self, profile, messages, output, json_mode, task):
        if self.transport:
            return self.transport(profile, messages, output, json_mode, task)
        if self.settings.remote_calls_disabled:
            raise ValueError("当前处于离线模式")
        from openai import OpenAI
        key = os.getenv(profile["api_key_env"], "")
        if not key:
            raise ValueError("模型密钥环境变量未配置")
        client = OpenAI(api_key=key, base_url=profile["base_url"], max_retries=0, timeout=max(self.settings.request_timeout,240))
        sampling = chat_sampling_options(profile, task)
        token_limit = "max_completion_tokens" if "reasoning_effort" in sampling else "max_tokens"
        args = dict(model=profile["model"], messages=messages, **sampling)
        args[token_limit] = output
        if json_mode:
            args["response_format"] = {"type":"json_object"}
        if "siliconflow" in profile["base_url"]:
            args["extra_body"] = {"enable_thinking":False}
            if "Qwen3.6" in profile["model"]:
                # Qwen3.6 uses the chat-template switch for non-thinking
                # generation.  The top-level SiliconFlow flag alone can
                # leave reasoning_content in the stream and consume the
                # writer's output allocation before visible prose starts.
                args["extra_body"]["chat_template_kwargs"] = {"enable_thinking": False}
            if reasoning_allowance(profile,task):
                args['extra_body'].update(enable_thinking=True,thinking_budget=reasoning_allowance(profile,task))
                if "Qwen3.6" in profile["model"]:
                    args["extra_body"]["chat_template_kwargs"] = {"enable_thinking": True}
            if task=="write" and ("Qwen3.5" in profile["model"] or "Qwen3.6" in profile["model"]):
                # Qwen's non-thinking generation recommendations. A frequency
                # penalty suppressed punctuation in the real manuscript tests.
                args.update(temperature=0.7,top_p=0.8,presence_penalty=1.5,frequency_penalty=0.0)
                args["extra_body"]["top_k"]=20
        if "siliconflow" in profile["base_url"]:
            # Network reads run behind an independent wall-time/cancellation guard.
            # Only this caller handles callbacks and persists visible progress.
            job_id = getattr(self._request_context, 'job_id', None)
            callback = getattr(self._request_context, 'on_chunk', None)
            def cancelled():
                if not job_id:
                    return False
                from .lifecycle import can_model
                return not can_model(self.store.get('jobs', job_id))
            deadline = profile.get('request_deadline_seconds', max(self.settings.request_timeout, 240))
            stream=bounded_stream(client,args,deadline=deadline,
                first_chunk_timeout=min(deadline,max(self.settings.request_timeout,60)),cancelled=cancelled)
            pieces=[]
            finish=None
            usage={}
            response_id=served_model=""
            try:
                for chunk in stream:
                    response_id=chunk.id
                    served_model=chunk.model
                    if chunk.usage:
                        usage=chunk.usage.model_dump()
                    if chunk.choices:
                        choice=chunk.choices[0]
                        if choice.delta.content:
                            pieces.append(choice.delta.content)
                            partial="".join(pieces)
                            if callback:callback(partial)
                            if len(partial)>=2048 and partial[-2048:].isspace():
                                finish="format_loop"
                                break
                            if json_mode and structured_loop(partial):
                                finish="format_loop"
                                break
                        if choice.finish_reason:finish=choice.finish_reason
            finally:
                stream.close()
                if callback and pieces:callback("".join(pieces),True)
            return dict(text="".join(pieces),finish_reason=finish,usage=usage,response_id=response_id,served_model=served_model)
        with client:
            result = client.chat.completions.create(**args)
        return dict(text=result.choices[0].message.content or "", finish_reason=result.choices[0].finish_reason,response_id=result.id,served_model=result.model,
                    usage=result.usage.model_dump() if result.usage else {})

