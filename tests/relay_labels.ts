// One lane's command and the label its relay is shown under. Read by tests/lane.test.ts as a
// module and by tests/test_batch_faces.py as the JSON between the brackets: keep it JSON.
export default [
  {"command": "hippo dispatch --kind impl --scope 'parser fix' -m gpt-6-luna -c model_reasoning_effort=high 'Fix the parser.'", "label": "hippo[gpt-6-luna:high]"},
  {"command": "hippo dispatch --kind=impl --scope=s --fast --model gpt-6-sol -c 'model_reasoning_effort=\"xhigh\"' -C wt 'go'", "label": "hippo[gpt-6-sol:xhigh]"},
  {"command": "hippo dispatch --kind impl --scope s -m gpt-6-luna \"It's a -c model_reasoning_effort=low sort of brief\"", "label": "hippo[gpt-6-luna]"},
  {"command": "hippo dispatch --kind impl --scope s 'go'", "label": "hippo[codex]"},
  {"command": "hippo dispatch --kind impl --scope s -c model_reasoning_effort=high 'go'", "label": "hippo[codex]"},
  {"command": "hippo dispatch --kind impl --scope s --model=gpt-6-sol 'go'", "label": "hippo[codex]"},
  {"command": "hippo dispatch --kind impl --scope s -m gpt-6-luna -c model_reasoning_effort=low -m gpt-6-sol 'go'", "label": "hippo[gpt-6-sol:low]"},
  {"command": "hippo dispatch --kind impl --scope '-m gpt-9' -- -m gpt-6-sol -c model_reasoning_effort=low --executor agy 'go'", "label": "hippo[gpt-6-sol:low]"},
  {"command": "hippo dispatch --kind impl --scope s -m 'odd (slug) one' -c model_reasoning_effort=high 'go'", "label": "hippo[oddslugone:high]"},
  {"command": "hippo dispatch --kind impl --scope s --executor agy --model gemini-4-hydrogen --effort high -p 'go'", "label": "hippo[gemini-4-hydrogen:high]"},
  {"command": "hippo dispatch --kind impl --scope s --executor=agy -C wt --model=gemini-4-hydrogen-low --print=go", "label": "hippo[gemini-4-hydrogen:low]"},
  {"command": "hippo dispatch --kind impl --scope s --executor agy --model gemini-4-carbon -p '--model=other is in the brief'", "label": "hippo[gemini-4-carbon]"},
  {"command": "hippo dispatch --kind impl --scope s --executor agy --effort high -p go", "label": "hippo[agy]"}
]
