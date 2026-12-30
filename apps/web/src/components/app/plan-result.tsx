import Image from 'next/image';
import Link from 'next/link';
import type { GeneratedMeal, GeneratedMealPlan } from '@petra/shared';

import { Eyebrow, PantryArt } from '@/components/ds';

const slotLabel = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);

/** A generated plan as recipe cards, a section per day. */
export function PlanResult({ plan }: { plan: GeneratedMealPlan }) {
  return (
    <div className="flex flex-col gap-lg">
      {plan.compromises.length ? (
        <ul
          role="alert"
          className="m-0 list-none rounded-md bg-signature-peach p-md text-body-md text-ink"
        >
          {plan.compromises.map(c => (
            <li key={c}>{c}</li>
          ))}
        </ul>
      ) : null}

      {plan.days.map(d => (
        <section key={d.day} aria-labelledby={`plan-day-${d.day}`}>
          <h3
            id={`plan-day-${d.day}`}
            className="m-0 mb-sm text-lead font-medium text-ink"
          >
            Day {d.day}
          </h3>
          <ul className="m-0 grid list-none grid-fill-220 gap-sm p-0">
            {d.meals.map(m => (
              <li key={m.slot} className="min-w-0">
                <MealCard meal={m} />
              </li>
            ))}
          </ul>
        </section>
      ))}

      {plan.notes.length ? (
        <section aria-labelledby="plan-notes-title">
          <h3
            id="plan-notes-title"
            className="m-0 mb-xs text-lead font-medium text-ink"
          >
            Notes
          </h3>
          <ul className="m-0 pl-md text-body-md text-body">
            {plan.notes.map(n => (
              <li key={n}>{n}</li>
            ))}
          </ul>
        </section>
      ) : null}
    </div>
  );
}

function MealCard({ meal }: { meal: GeneratedMeal }) {
  const { recipe } = meal;
  const minutes = recipe?.totalTime ?? meal.prepMinutes;
  const detail = [
    minutes ? `${minutes} min` : null,
    recipe?.nutrition ? `${Math.round(recipe.nutrition.calories)} kcal` : null,
  ]
    .filter(Boolean)
    .join(' · ');

  const body = (
    <>
      <div className="relative aspect-[16/9] w-full bg-signature-cream">
        {recipe?.imageUrl ? (
          <Image
            src={recipe.imageUrl}
            alt=""
            fill
            sizes="(min-width: 640px) 280px, 100vw"
            className="object-cover"
          />
        ) : (
          <div
            className="flex h-full items-center justify-center"
            aria-hidden
          >
            <PantryArt name={meal.title} size={56} />
          </div>
        )}
      </div>
      <div className="flex flex-1 flex-col gap-1 p-md">
        <Eyebrow>{slotLabel(meal.slot)}</Eyebrow>
        <h4 className="m-0 text-body-lg font-medium leading-snug text-ink">
          {meal.title}
        </h4>
        {detail ? (
          <p className="m-0 text-label-sm text-muted-foreground">{detail}</p>
        ) : null}
        {meal.description ? (
          <p className="m-0 text-body-md text-body">{meal.description}</p>
        ) : null}
        {!recipe && meal.ingredients.length ? (
          <p className="m-0 mt-xs text-label-sm text-muted-foreground">
            {meal.ingredients.join(', ')}
          </p>
        ) : null}
      </div>
    </>
  );

  const surface =
    'flex h-full flex-col overflow-hidden rounded-md border border-border bg-background';

  return recipe ? (
    <Link
      href={`/dashboard/recipes/${recipe.id}`}
      className={`${surface} active:bg-surface-soft`}
    >
      {body}
    </Link>
  ) : (
    <div className={surface}>{body}</div>
  );
}
