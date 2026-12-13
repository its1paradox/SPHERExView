const tools = ['timeline', 'detectors'];
const fields = ['ra', 'dec', 'size', 'survey', 'release'];

export function workspaceLink(target, tab = 'timeline') {
  const params = new URLSearchParams();
  for (const key of fields) params.set(key, target[key]);
  params.set('tab', tab);
  for (const name of tools) {
    const recipe = new URLSearchParams(target.tools?.[name]?.hash?.replace(/^#/, '') || '');
    for (const key of [...fields, 'result', 'refresh']) recipe.delete(key);
    if (recipe.size) params.set(name, recipe.toString());
  }
  return 'workspace.html#' + params;
}

export function readWorkspace(hash) {
  const params = new URLSearchParams(hash.slice(1));
  const target = Object.fromEntries(fields.map(key => [key, params.get(key)]));
  const recipes = {};
  for (const name of tools) {
    const recipe = new URLSearchParams(params.get(name) || '');
    if (name === 'detectors' && !params.has(name)) {
      recipe.set('pinra', target.ra);
      recipe.set('pindec', target.dec);
    }
    for (const key of fields) recipe.set(key, target[key]);
    recipes[name] = '#' + recipe;
  }
  return { target, recipes, tab: params.get('tab') === 'detectors' ? 'detectors' : 'timeline' };
}
