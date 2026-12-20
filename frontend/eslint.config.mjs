import next from "eslint-config-next";

const config = [
  ...next,
  { ignores: [".next/", "node_modules/", "src/lib/api/schema.ts", "next-env.d.ts"] },
];

export default config;
