# pyflow-agent

A small workflow runner for the command line. Describe a few steps in JSON, and
`pyflow-agent` runs them in order, retries flaky ones, and logs how long each
step took. It uses only the Python standard library, so there is nothing to install.

Requires Python 3.8+.

## Get it

```bash
git clone https://github.com/Reemesh123/pyflow-agent.git
cd pyflow-agent
```

## Usage

```bash
# run a workflow
python pyflow_agent.py --workflow workflow.json

# check the definition and walk through the steps without touching the network or disk
python pyflow_agent.py --workflow workflow.json --dry-run
```

Exit codes: `0` success, `1` a step failed after all retries, `2` the workflow
file is missing or invalid.

## Sample workflow

`workflow.json`:

```json
{
  "name": "github-profile",
  "retries": 2,
  "retry_delay": 1.0,
  "steps": [
    {
      "name": "fetch_profile",
      "type": "http_get",
      "url": "https://api.github.com/users/Reemesh123",
      "timeout": 10
    },
    {
      "name": "preview",
      "type": "transform_text",
      "input": "fetch_profile",
      "operation": "truncate",
      "length": 200
    },
    {
      "name": "save_profile",
      "type": "save_json",
      "input": "fetch_profile",
      "parse": true,
      "path": "output/profile.json"
    },
    {
      "name": "save_preview",
      "type": "save_json",
      "input": "preview",
      "path": "output/preview.json"
    }
  ]
}
```

Example output (logs go to stderr):

```
12:30:01 INFO    workflow 'github-profile': 4 step(s)
12:30:02 INFO    [1/4] fetch_profile (http_get) ok in 0.41s
12:30:02 INFO    [2/4] preview (transform_text) ok in 0.00s
12:30:02 INFO    [3/4] save_profile (save_json) ok in 0.00s
12:30:02 INFO    [4/4] save_preview (save_json) ok in 0.00s
12:30:02 INFO    workflow 'github-profile' finished in 0.42s
```

## Steps

Every step accepts an optional `name` (defaults to `step<N>`), `input`, `retries`
and `retry_delay`. By default a step receives the output of the previous step.
Set `input` to the name of any earlier step to use its output instead.

| Type | Options | Output |
| --- | --- | --- |
| `http_get` | `url` (http/https), `timeout` (seconds, default 10) | response body as text |
| `transform_text` | `operation`: `upper`, `lower`, `title`, `strip`, `replace` (`find`, `replace`), `truncate` (`length`) | transformed text |
| `save_json` | `path`, `parse` (decode text as JSON first, default `false`) | path written |

## Retries

`retries` and `retry_delay` can be set at the workflow level and overridden per
step. A step is attempted `retries + 1` times, waiting `retry_delay`, then
`2 * retry_delay`, then `4 * retry_delay`, and so on between attempts. Defaults
are 2 retries and a 1 second delay.

## Dry run

`--dry-run` validates the workflow and walks each step without side effects.
`http_get` returns a placeholder instead of making a request, `save_json` logs
the file it would write, and `transform_text` runs on the placeholder text.

## Tests

```bash
python -m unittest -v
```

The tests mock all network access, so they run offline.