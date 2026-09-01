import { defineConfig } from 'vite';
export default defineConfig({
  build: {
    lib: {
      entry: 'src/ark-memory-browser.js',
      name: 'ArkMemoryBrowser',
      fileName: 'ark-memory-browser',
      formats: ['es'],
    },
    outDir: 'dist',
    emptyOutDir: true,
  },
  test: {
    environment: 'happy-dom',
    include: ['src/**/*.test.js'],
  },
});
