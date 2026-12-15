# Template for deploy/secrets/app_secrets.sh (mode 600). Fill in on the server only; never commit.
export PT_SESSION_SECRET=''     # python3 -c "import secrets; print(secrets.token_urlsafe(48))"
export PT_OIDC_CLIENT_SECRET='' # Entra app registration -> Certificates & secrets
export PT_LOCAL_ADMIN_PASSWORD='' # only with PT_REQUIRE_ENTRA=false: the first local admin's password, 12+ characters
export PT_SMTP_USERNAME=''
export PT_SMTP_PASSWORD=''
export PT_SAM_API_KEY=''      # optional: SAM.gov -> Account Details -> Public API Key, from a user with a role in the company's registration
