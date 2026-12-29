// ESLint configuration enforcing TSDoc/JSDoc comments on exported TypeScript declarations.
// Applied only to new or changed public symbols in pull requests (see app/scripts/check-ts-docs.mts
// and.github/scripts/check-doc-comments.py), never across untouched symbols.
import type { Linter } from "eslint";
import jsdoc from "eslint-plugin-jsdoc";
import tseslint from "typescript-eslint";

/** ESLint flat config requiring JSDoc/TSDoc comments on exported TypeScript declarations. */
const docsLintConfig: Linter.Config[] = [
  {
    ignores: [
      "**/dist/**",
      "**/node_modules/**",
      "core-client/src/generated/**",
      "*/test/**",
      "*/testing/**",
      "*/scripts/**",
      "test/**",
      "scripts/**",
      "*.config.ts",
      "*/vite.config.ts",
    ],
  },
  {
    files: ["*/src/**/*.{ts,tsx}"],
    linterOptions: {
      // Inline `eslint-disable` comments must never silently bypass doc-comment enforcement.
      noInlineConfig: true,
    },
    languageOptions: {
      parser: tseslint.parser,
      parserOptions: {
        ecmaFeatures: { jsx: true },
      },
    },
    plugins: {
      jsdoc,
    },
    settings: {
      jsdoc: {
        mode: "typescript",
      },
    },
    rules: {
      "jsdoc/require-jsdoc": [
        "error",
        {
          publicOnly: true,
          checkConstructors: false,
          require: {
            FunctionDeclaration: true,
            MethodDefinition: true,
            ClassDeclaration: true,
            ArrowFunctionExpression: true,
            FunctionExpression: true,
          },
          contexts: [
            "ExportNamedDeclaration > TSInterfaceDeclaration",
            "ExportDefaultDeclaration > TSInterfaceDeclaration",
            "ExportNamedDeclaration > TSTypeAliasDeclaration",
            "ExportNamedDeclaration > TSEnumDeclaration",
            "ExportNamedDeclaration > VariableDeclaration",
          ],
        },
      ],
    },
  },
];

export default docsLintConfig;
