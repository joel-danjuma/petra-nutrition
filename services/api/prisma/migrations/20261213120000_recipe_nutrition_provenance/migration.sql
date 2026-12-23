-- Grounded nutrition: an `estimated` flag on every recipe's nutrition, and a
-- provenance row per recipe saying which food-database rows produced it.
--
-- Existing rows default to estimated = true. They were written by the LLM
-- enrichment, or by imports of unknown origin; only the agent's grounded
-- calculation, run by enrichment or `db:backfill-nutrition`, writes false.

-- AlterTable
ALTER TABLE "recipe_nutrition" ADD COLUMN "estimated" BOOLEAN NOT NULL DEFAULT true;

-- CreateTable
CREATE TABLE "recipe_nutrition_provenance" (
    "id" TEXT NOT NULL,
    "recipeId" TEXT NOT NULL,
    "calculation" TEXT NOT NULL,
    "datasets" TEXT[],
    "matched" INTEGER NOT NULL,
    "unmatched" INTEGER NOT NULL,
    "items" JSONB NOT NULL,
    "computedAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "recipe_nutrition_provenance_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE UNIQUE INDEX "recipe_nutrition_provenance_recipeId_key" ON "recipe_nutrition_provenance"("recipeId");

-- AddForeignKey
ALTER TABLE "recipe_nutrition_provenance" ADD CONSTRAINT "recipe_nutrition_provenance_recipeId_fkey" FOREIGN KEY ("recipeId") REFERENCES "recipes"("id") ON DELETE CASCADE ON UPDATE CASCADE;
