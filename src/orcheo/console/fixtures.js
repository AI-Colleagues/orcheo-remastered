// Starting points for publication fixtures, worked out from a candidate lock.
// The author still says what every call should receive and what the recipe
// should return; this fills in what the plan would send for sample values.
// No imports, so the Python tests can run it against the real fixture checks.

const isReference = (expr) => Boolean(expr) && typeof expr === "object" && !Array.isArray(expr) && Object.keys(expr).length === 1 && Array.isArray(expr.$state);

// A dict that looks like a reference is wrapped in $object by the compiler.
const entries = (expr) => Object.entries(expr.$object ?? expr);

// An argument or output expression with its state references filled in,
// or undefined when a value it needs is missing.
export function evaluate(expr, state) {
  if (isReference(expr)) {
    let value = state;
    for (const part of expr.$state) {
      const inside = Array.isArray(value) ? typeof part === "number" && part < value.length && part >= -value.length : value !== null && typeof value === "object" && typeof part === "string" && Object.hasOwn(value, part);
      if (!inside) return undefined;
      value = Array.isArray(value) ? value.at(part) : value[part];
    }
    return value;
  }
  if (Array.isArray(expr)) {
    const values = expr.map((item) => evaluate(item, state));
    return values.includes(undefined) ? undefined : values;
  }
  if (expr !== null && typeof expr === "object") {
    const pairs = entries(expr).map(([key, item]) => [key, evaluate(item, state)]);
    return pairs.some(([, value]) => value === undefined) ? undefined : Object.fromEntries(pairs);
  }
  return expr;
}

function contractOf(lock, step) {
  const { tool, pin } = lock.plan.steps[step];
  const dot = tool.indexOf(".");
  const manifest = lock.manifests.find((item) => item.package === tool.slice(0, dot) && item.version === pin.version);
  return manifest?.tools?.[tool.slice(dot + 1)];
}

export function targetFor(lock, step) {
  const { tool, pin } = lock.plan.steps[step];
  const target = { tool, connection: pin.connection };
  // A remote tool has no package version.
  if (contractOf(lock, step)?.decoder !== "remote") target.version = pin.version;
  if ("connectionId" in pin) target.connectionId = pin.connectionId;
  return target;
}

// A small value that satisfies the usual constraints of a JSON schema.
function sample(schema = {}, name = "value") {
  if ("const" in schema) return schema.const;
  if (schema.enum?.length) return schema.enum[0];
  if ("default" in schema) return schema.default;
  const choice = schema.anyOf ?? schema.oneOf;
  if (choice?.length) return sample(choice[0], name);
  const types = [schema.type].flat();
  const type = types.find((item) => item && item !== "null") ?? (schema.properties ? "object" : types[0]);
  if (type === "integer" || type === "number") {
    const low = schema.minimum ?? (schema.exclusiveMinimum !== undefined ? schema.exclusiveMinimum + 1 : 1);
    return schema.maximum !== undefined && low > schema.maximum ? schema.maximum : low;
  }
  if (type === "boolean") return true;
  if (type === "null") return null;
  if (type === "array") return Array.from({ length: schema.minItems ?? 0 }, () => sample(schema.items, name));
  if (type === "object") {
    return Object.fromEntries((schema.required ?? []).map((key) => [key, sample(schema.properties?.[key], key)]));
  }
  const text = `sample-${name}`.padEnd(schema.minLength ?? 0, "x");
  return schema.maxLength !== undefined ? text.slice(0, schema.maxLength) : text;
}

// Every path into a step's result that a later argument or the output reads.
function pathsRead(plan, step) {
  const paths = [];
  const visit = (expr) => {
    if (isReference(expr)) {
      if (expr.$state[0] === step) paths.push(expr.$state.slice(1));
    } else if (Array.isArray(expr)) expr.forEach(visit);
    else if (expr !== null && typeof expr === "object") entries(expr).forEach(([, item]) => visit(item));
  };
  Object.values(plan.steps).forEach((item) => Object.values(item.args).forEach(visit));
  visit(plan.output);
  return paths;
}

// A tool result holding every field the recipe reads from it.
function sampleResult(schema, paths) {
  let result = sample(schema, "result");
  for (const path of paths) {
    let parent = null;
    let key = null;
    let value = result;
    let shape = schema;
    path.forEach((part, index) => {
      const list = typeof part === "number";
      if (value === null || typeof value !== "object" || Array.isArray(value) !== list) {
        value = list ? [] : {};
        if (parent === null) result = value;
        else parent[key] = value;
      }
      shape = (list ? shape?.items : shape?.properties?.[part]) ?? {};
      if (list) while (value.length <= Math.max(part, -part - 1)) value.push(sample(shape, "item"));
      else if (!Object.hasOwn(value, part)) value[part] = sample(shape, part);
      parent = value;
      key = list ? (part < 0 ? value.length + part : part) : part;
      value = parent[key];
      // A later part needs a container where the schema gave no shape.
      if (index < path.length - 1 && (value === null || typeof value !== "object")) {
        value = typeof path[index + 1] === "number" ? [] : {};
        parent[key] = value;
      }
    });
  }
  return result;
}

export function fixtureSkeleton(lock) {
  const { plan } = lock;
  const inputs = Object.fromEntries(Object.entries(plan.inputs.properties ?? {}).map(([name, schema]) => [name, sample(schema, name)]));
  const state = { ...inputs };
  const steps = {};
  for (const name of plan.route) {
    const args = evaluate(plan.steps[name].args, state) ?? {};
    const returns = sampleResult(contractOf(lock, name)?.result, pathsRead(plan, name));
    state[name] = returns;
    steps[name] = { expectTarget: targetFor(lock, name), expectArgs: args, returns };
  }
  return { inputs, steps, expectCalls: [...plan.route], expectOutputs: evaluate(plan.output, state) ?? {} };
}

// What the recipe would return, given every result a fixture supplies.
export function plannedOutputs(lock, fixture) {
  const state = { ...(fixture?.inputs ?? {}) };
  for (const name of lock.plan.route) {
    const supplied = fixture?.steps?.[name];
    if (supplied) state[name] = supplied.returns;
  }
  return evaluate(lock.plan.output, state);
}

// What the plan would send at a step, given a fixture's inputs and the results
// it supplies for the earlier steps.
export function plannedArgs(lock, step, fixture) {
  const state = { ...(fixture?.inputs ?? {}) };
  for (const name of lock.plan.route) {
    if (name === step) return evaluate(lock.plan.steps[step].args, state);
    const supplied = fixture?.steps?.[name];
    if (supplied) state[name] = supplied.returns;
  }
  return undefined;
}
