import type { Metadata } from 'next';

export const metadata: Metadata = { title: 'Privacy', description: 'How Petra collects, uses and protects your data.' };

export default function PrivacyPage() {
  return (
    <article className="legal-prose mx-auto max-w-reading px-gutter pb-band pt-hero-top">
        <h1>Privacy Policy</h1>
        <p className="legal-prose__meta">Last updated: September 7, 2025</p>

        <h2>1. Information We Collect</h2>
        <p>We collect information you provide directly, including:</p>
        <ul>
          <li>Account information (name, email, password)</li>
          <li>Profile data (health stats, dietary preferences)</li>
          <li>Pantry items and meal plan data you create</li>
          <li>Chat messages sent to our AI assistant</li>
        </ul>

        <h2>2. How We Use Your Information</h2>
        <p>We use your information to:</p>
        <ul>
          <li>Provide and personalize the Service</li>
          <li>Process your subscription and payments</li>
          <li>Send transactional emails (receipts, password resets)</li>
          <li>Improve our AI models and features</li>
        </ul>

        <h2>3. Data Storage & Security</h2>
        <p>Your data is stored on secure servers and encrypted in transit using TLS. Sensitive data (passwords, health information) is encrypted at rest. We retain your data as long as your account is active.</p>

        <h2>4. Third-Party Services</h2>
        <p>We use the following third-party services:</p>
        <ul>
          <li><strong>OpenRouter</strong> — AI chat, meal plans, and pantry photo and receipt recognition. OpenRouter passes each request to the company that runs the AI model; we ask it to use only companies that do not store or train on your data</li>
          <li><strong>OpenFoodFacts</strong> — Barcode product lookup</li>
        </ul>

        <h2>5. Your Rights</h2>
        <p>You have the right to access, correct, or delete your personal data at any time. You can delete your account from your Profile settings or by contacting us.</p>

        <h2>6. Cookies</h2>
        <p>We use cookies for authentication sessions. We do not use tracking or advertising cookies.</p>

        <h2>7. Children's Privacy</h2>
        <p>The Service is not directed to children under 13. We do not knowingly collect information from children under 13.</p>

        <h2>8. Contact</h2>
        <p>Questions about privacy? Contact us at <a href="mailto:privacy@petra.ai">privacy@petra.ai</a>.</p>
    </article>
  );
}
