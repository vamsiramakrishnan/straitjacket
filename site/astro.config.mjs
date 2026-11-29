import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import remarkMath from 'remark-math';
import rehypeKatex from 'rehype-katex';

// Deployed under GitHub Pages at /straitjacket/ — adjust `site`/`base` if
// you host elsewhere.
export default defineConfig({
  site: 'https://vamsiramakrishnan.github.io',
  base: '/straitjacket',
  // Render math in the design notes instead of leaking raw TeX onto the page.
  markdown: {
    remarkPlugins: [remarkMath],
    rehypePlugins: [rehypeKatex],
  },
  integrations: [
    starlight({
      title: 'straitjacket',
      components: {
        Hero: './src/components/LandingHero.astro',
        Search: './src/components/Search.astro',
      },
      description:
        'A context sidecar for coding agents. Cut wasteful token spend, reduce turns with LSP, and delay context compaction — without lossy compression.',
      social: [
        {
          icon: 'github',
          label: 'GitHub',
          href: 'https://github.com/vamsiramakrishnan/straitjacket',
        },
      ],
      sidebar: [
        {
          label: 'Start here',
          items: [
            { label: 'Why straitjacket', slug: 'guides/why-straitjacket' },
            { label: 'How it works', slug: 'start/how-it-works' },
            { label: 'Getting started', slug: 'start/getting-started' },
            { label: 'Core concepts', slug: 'start/concepts' },
          ],
        },
        {
          label: 'Guides',
          items: [
            { label: 'Workflows', slug: 'guides/use-cases' },
            { label: 'Language servers (LSP)', slug: 'guides/lsp' },
            { label: 'Code search', slug: 'guides/code-search' },
            { label: 'Lossless rescue & compaction', slug: 'design/lossless-rescue' },
            { label: 'Skills and tools', slug: 'design/capability-surface' },
            { label: 'Prompt prefixes', slug: 'guides/query-aware-selection' },
            { label: 'Edit and verify', slug: 'guides/edit-loop' },
            { label: 'Anchored addresses', slug: 'guides/anchors' },
            { label: 'Host capabilities', slug: 'guides/host-capabilities' },
            { label: 'Agent integrations', slug: 'guides/agent-integrations' },
            { label: 'Pastes and media', slug: 'guides/pastes-and-media' },
            { label: 'Harness collaboration', slug: 'guides/harness-collaboration' },
            { label: 'ACP orchestration', slug: 'guides/acp' },
            { label: 'Worker routing', slug: 'guides/routing' },
            { label: 'Gemini model selection', slug: 'guides/native-agy-sessions' },
            { label: 'Tool SDK', slug: 'guides/tool-sdk' },
            { label: 'CLI guide', slug: 'guides/cli' },
            { label: 'Configuration', slug: 'guides/configuration' },
            { label: 'Troubleshooting & FAQ', slug: 'guides/troubleshooting' },
          ],
        },
        {
          label: 'Contributing',
          items: [
            { label: 'Architecture & code map', slug: 'contributing/architecture' },
            { label: 'Writing a profile', slug: 'contributing/writing-a-profile' },
            { label: 'Visual design', slug: 'contributing/visual-design' },
          ],
        },
        {
          label: 'Design & internals',
          collapsed: true,
          items: [
            { label: 'Theory', slug: 'design/theory' },
            { label: 'The EDC', slug: 'design/edc' },
            { label: 'The Algebra', slug: 'design/algebra' },
            { label: 'Digest closure', slug: 'design/digest-closure' },
            { label: 'Evidence plans', slug: 'design/evidence-plans' },
            { label: 'Ladders', slug: 'design/ladders' },
            { label: 'Reflex', slug: 'design/reflex' },
            { label: 'Priced context', slug: 'design/priced-context' },
            { label: 'Replacement surface', slug: 'design/replacement-surface' },
            { label: 'Substrate', slug: 'design/substrate' },
            { label: 'ctx ask', slug: 'design/ask' },
          ],
        },
      ],
      customCss: ['katex/dist/katex.min.css', './src/styles/docs.css'],
    }),
  ],
});
