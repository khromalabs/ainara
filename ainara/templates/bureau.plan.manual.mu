{{! Manual projection of the Conductor plan format contract — rendered by ainara/bureau/plan_schema.py from resources/contracts/bureau.plan.yml. All substitutions are raw (triple-mustache): the content contains quotes, block scalars and dollar-brace binding syntax that must pass through verbatim; Mustache never re-parses substituted values, so the bindings inside them are safe here. }}
# Conductor plan format contract (v{{{version}}})

Authoritative format reference for Conductor plans — YAML artifacts the
Bureau Conductor executes as deterministic step DAGs. Compose plans against
this contract exactly; the validator rejects anything it does not accept.

## Top level

{{{top_level}}}

## Steps — common fields

{{{step_common}}}

## Step types

{{{step_types}}}

## Reference (binding) syntax

{{{bindings}}}

## !include directives

{{{includes}}}

## Built-in static roots

{{{builtins}}}

## Complete example

```yaml
{{{example}}}```
