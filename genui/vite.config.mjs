import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

// The display blocks (StepFlow, Timeline, FeatureGrid...) and their styles come from src/vendor/.
// Only the zc- rules are taken from chat-answer.css, which also styles app chrome.
const template = fileURLToPath(new URL('./src/vendor/', import.meta.url));
// Whole rules, not lines: a rule or a comment can run over several lines, and keeping only some of its lines
// leaves a brace or a comment open that swallows every rule after it. An @media block keeps its zc- rules.
function rules(css) {
  const out = [];
  let depth = 0, start = 0;
  for (let i = 0; i < css.length; i++) {
    if (css[i] === '{') depth++;
    else if (css[i] === '}' && --depth === 0) { out.push(css.slice(start, i + 1).trim()); start = i + 1; }
  }
  return out;
}
function zcOnly(css) {
  return rules(css.replace(/\/\*[\s\S]*?\*\//g, '')).flatMap(rule => {
    if (!rule.startsWith('@')) return rule.includes('zc-') ? [rule] : [];
    const open = rule.indexOf('{'), inner = zcOnly(rule.slice(open + 1, -1));
    return inner ? [`${rule.slice(0, open)}{${inner}}`] : [];
  }).join('\n');
}
writeFileSync(new URL('./src/zc.generated.css', import.meta.url), zcOnly(readFileSync(template + 'chat-answer.css', 'utf8')));

// The chat catalog (react-ui/genui-lib) carries its own copy of the theme context, which no provider it exports
// can set, so its charts ignore the ThemeProvider and draw every series in near-identical default blues. Its
// useTheme is pointed at the main package's, the one main.jsx provides. If a new version changes that line, the
// build stops here rather than quietly losing the palette again.
const sharedTheme = {
  name: 'genui-lib-shared-theme',
  transform(code, id) {
    if (!id.replace(/\\/g, '/').includes('@openuidev/react-ui/dist/genui-lib/index.mjs')) return null;
    const line = 'const useTheme = () => useContext(ThemeContext);';
    if (!code.includes(line)) throw new Error('genui-lib: its useTheme line changed; check the chart palette fix in vite.config.mjs');
    return { code: `import { useTheme as sharedUseTheme } from '@openuidev/react-ui';\n` + code.replace(line, 'const useTheme = sharedUseTheme;'), map: null };
  },
};

export default defineConfig({
  plugins: [react(), sharedTheme],
  base: './',  // the stylesheet finds its fonts next to it, in /static/genui/fonts/
  define: { 'process.env.NODE_ENV': '"production"' },
  // The template files import react and OpenUI from outside this folder: resolve them here, one copy each.
  resolve: { dedupe: ['react', 'react-dom', 'zod', '@openuidev/react-lang', '@openuidev/react-ui', '@openuidev/react-headless'] },
  build: {
    outDir: 'dist', emptyOutDir: true, minify: 'esbuild', cssCodeSplit: false, sourcemap: false,
    // An app-style build (not library mode), so the module is minified; one file, loaded by the page on demand.
    rollupOptions: { input: 'src/main.jsx', preserveEntrySignatures: 'exports-only',
      // One stylesheet, genui.css; the math fonts it points at go in fonts/.
      output: { format: 'es', inlineDynamicImports: true, entryFileNames: 'genui.js',
        assetFileNames: info => (/\.css$/.test(info.names?.[0] || info.name || '') ? 'genui[extname]' : 'fonts/[name][extname]') } },
  },
});
