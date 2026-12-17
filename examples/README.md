# Ask a question about the local model service

This example answers from four reviewed passages in the [gateway guide](../modules/gateway/README.md).
They cover signing-key freshness, the stream deadline, the shared budget window and
reservations after cancellation. The application sends those passages and your question to
the model. It accepts a single passage letter after trimming surrounding whitespace.
The application supplies the quote and section link. Any other complete text, including
`NONE` or multiple letters, produces an abstention. A valid selection proves where the
words came from. Check that they actually answer the question.

## Run the example

Start the [local model service](../modules/gateway/README.md#run-a-local-model-service)
with an approved alias and a matching test workload. Use only a trusted local listener
and synthetic data. The service uses plain HTTP on IPv4 loopback. Supply the short-lived
workload token to the example process through `MODEL_WORKLOAD_TOKEN`. Keep it out of
command arguments and files. From the repository root with Python 3.11 or newer, set
`MODEL_PORT` to the port from the service's listening event and use your approved alias.

```sh
printf '%s\n' 'When is a cancelled reservation released?' | python -m examples.guide "$MODEL_PORT" summary
```

In PowerShell, pipe the same question to the command.

```powershell
'When is a cancelled reservation released?' | python -m examples.guide $env:MODEL_PORT summary
```

The example reads one UTF-8 question from standard input until EOF, up to 2048 bytes
including the final newline. Exit 0 prints a JSON object with `status` set to `selected`,
the exact quote with line wrapping removed, its repository-relative `source` and the
gateway's `trace_id`. Exit 3 prints only `status` set to `abstained` and the trace ID.
Exit 1 reports an input, service or protocol error on standard error. A truncated
generation is an error even if the partial text looks like a passage letter.

## Use the Python client

```python
import os
from examples.guide import ask

answer = ask(int(os.environ["MODEL_PORT"]), "summary", os.environ["MODEL_WORKLOAD_TOKEN"],
             "How long is the overall stream deadline?")
print(answer)
```

For another application, [`complete(port, alias, token, system, question)`](model_client.py)
returns the model text and trace ID or raises `ClientError`. Treat the text as untrusted.
The client sends one ordinary request to `/v1/chat/completions`, with a 60-second socket
timeout per operation and a 256 KiB body limit in either direction. It does not follow
redirects or retry requests. A request may already have consumed quota. Common refusals
include `request_limit`, `token_limit` and `provider_rate_limited`.

The example includes only public guide text. It reads no document paths at runtime,
has no retrieval service and calls no MCP tools. To change the approved collection,
edit [the passages](guide.py) and run the checks below. They compare each quotation
with the cited section and exercise the CLI through the local gateway with a controlled
provider. They do not measure a model's ability to select the relevant passage.

```sh
python -m unittest discover -s tests -p guide_test.py -v
```

## Compare model changes

Use an isolated test workload on the same local service as above. The
[evaluation](evaluate_guide.py) makes up to 16 ordinary requests in sequence. It sends
two questions per passage and eight related questions the collection cannot answer.
It spends the workload's normal request and token budgets, including the output
allowance on each accepted call. Allow enough time for any previous quota window to
expire. The command does not install or start a model.

```sh
python -m examples.evaluate_guide "$MODEL_PORT" summary
```

Record the checkout revision, approved model revision and serving settings alongside
the report. Repeat with the same cases, passages, prompt and provider settings when
comparing models. Keep the model fixed when comparing prompts. Use the same warm-up
procedure for both runs. The JSON report omits questions, responses and trace IDs.

| Outcome | Meaning |
| --- | --- |
| `correct_selection` | Both the quote and section match the expected passage. |
| `wrong_selection` | Another approved passage was selected. |
| `missed_answer` | The application abstained on an answerable question. |
| `correct_abstention` | The application abstained when the guide lacked an answer. |
| `unsupported_answer` | The application selected a passage for an unsupported question. |
| `invalid_evidence` | The answer has an invalid shape, trace ID or quote and source pair. |

The score measures the application. An unrecognized model reply becomes an abstention
just as it does in the guide CLI. Use new questions to assess generalization.

- Exit 0 (`passed`) requires eight correct selections and eight correct abstentions.
- Exit 2 (`mismatch`) means all cases ran and at least one result was incorrect.
- Exit 1 (`incomplete`) on a client error stops at the first failure without retrying.
  Compare `completed` with `total` before using the counts. Invalid command usage,
  missing credentials or an invalid case set can instead produce a one-line diagnostic.

`median_ms` covers completed requests only, including the first call and any model
startup it triggered. It is null if no request completed. Run the deterministic checks
with `python -m unittest discover -s tests -p guide_eval_test.py`. They use a controlled
provider and require no model.
