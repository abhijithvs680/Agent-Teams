import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

// The display blocks (StepFlow, Timeline, FeatureGrid...) and their styles come from src/vendor/.
// Only the zc- rules are taken from chat-answer.css, which also styles app chrome.
const template = fileURLToPath(new URL('./src/vendor/', import.meta.url));
writeFileSync(new URL('./src/zc.generated.css', import.meta.url),
  readFileSync(template + 'chat-answer.css', 'utf8').split('\n').filter(line => line.includes('zc-')).join('\n'));

export default defineConfig({
  plugins: [react()],
  define: { 'process.env.NODE_ENV': '"production"' },
  // The template files import react and OpenUI from outside this folder: resolve them here, one copy each.
  resolve: { dedupe: ['react', 'react-dom', 'zod', '@openuidev/react-lang', '@openuidev/react-ui', '@openuidev/react-headless'] },
  build: {
    outDir: 'dist', emptyOutDir: true, minify: 'esbuild', cssCodeSplit: false, sourcemap: false,
    // An app-style build (not library mode), so the module is minified; one file, loaded by the page on demand.
    rollupOptions: { input: 'src/main.jsx', preserveEntrySignatures: 'exports-only',
      output: { format: 'es', inlineDynamicImports: true, entryFileNames: 'genui.js', assetFileNames: 'genui[extname]' } },
  },
});
