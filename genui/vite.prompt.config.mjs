import { defineConfig } from 'vite';
// Bundles scripts/prompt.mjs for node: the shared template files are pulled in, packages stay in node_modules.
export default defineConfig({
  resolve: { dedupe: ['react', 'react-dom', 'zod', '@openuidev/react-lang', '@openuidev/react-ui', '@openuidev/react-headless'] },
  build: { ssr: 'scripts/prompt.mjs', outDir: 'dist-prompt', emptyOutDir: true, rollupOptions: { output: { entryFileNames: 'prompt.mjs' } } },
});
