// Writes the instructions agents get for drawing views, from the same library the page renders with.
import { writeFileSync } from 'node:fs';
import { promptLibrary, notOffered, rules, examples } from '../src/library.mjs';
// The OpenUI catalog's own rules still describe components not offered (EntityList): leave those lines out.
const text = promptLibrary.prompt({ inlineMode: true, additionalRules: rules, examples })
  .split('\n').filter(line => !notOffered.some(name => line.startsWith(`- ${name} `))).join('\n');
writeFileSync(new URL('../dist/prompt.txt', import.meta.url), text);
console.log(`prompt.txt: ${text.length} characters`);
