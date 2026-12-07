import { Streamdown, defaultRehypePlugins } from "streamdown";
import type { StreamdownProps } from "streamdown";
import { code } from "@streamdown/code";
import { createMathPlugin } from "@streamdown/math";
import { mermaid } from "@streamdown/mermaid";

const math = createMathPlugin({ singleDollarTextMath: true });

type RehypePlugin = NonNullable<StreamdownProps["rehypePlugins"]>[number];

interface SanitizeSchema {
  tagNames?: string[];
  attributes?: Record<string, unknown>;
}

// Теги, через которые картинка грузится в обход проверки harden: она смотрит
// только `img[src]` и `a[href]`, а `<picture><source srcset>` схема sanitize
// пропускает.
const FORBIDDEN_IMAGE_TAGS = new Set(["picture", "source"]);

function buildRehypePlugins(): RehypePlugin[] {
  const [sanitizePlugin, defaultSchema] = defaultRehypePlugins.sanitize as [
    unknown,
    SanitizeSchema,
  ];
  const [hardenPlugin] = defaultRehypePlugins.harden as [unknown];

  const attributes = { ...defaultSchema.attributes };
  for (const tag of FORBIDDEN_IMAGE_TAGS) delete attributes[tag];

  const schema: SanitizeSchema = {
    ...defaultSchema,
    tagNames: (defaultSchema.tagNames ?? []).filter(
      (tag) => !FORBIDDEN_IMAGE_TAGS.has(tag),
    ),
    attributes,
  };

  // Свой список заменяет стандартный целиком, поэтому raw и sanitize
  // перечислены явно. Картинки пропускаются только со своего origin; схема
  // sanitize дополнительно оставляет у src лишь http(s), так что data: и blob:
  // в markdown не проходят. Ссылки остаются как в стандартном списке.
  return [
    defaultRehypePlugins.raw,
    [sanitizePlugin, schema],
    [
      hardenPlugin,
      {
        allowedImagePrefixes: [window.location.origin],
        allowedLinkPrefixes: ["*"],
        allowedProtocols: ["*"],
        defaultOrigin: window.location.origin,
      },
    ],
  ] as RehypePlugin[];
}

const rehypePlugins = buildRehypePlugins();

interface MarkdownRendererProps {
  children: string;
  isStreaming?: boolean;
}

export function MarkdownRenderer({
  children,
  isStreaming,
}: MarkdownRendererProps) {
  return (
    <Streamdown
      plugins={{ code, math, mermaid }}
      rehypePlugins={rehypePlugins}
      mode={isStreaming ? "streaming" : "static"}
      animated={isStreaming}
      isAnimating={isStreaming}
    >
      {children}
    </Streamdown>
  );
}
