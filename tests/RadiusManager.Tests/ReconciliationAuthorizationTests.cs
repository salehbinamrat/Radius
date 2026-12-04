using System.Security.Claims;
using RadiusManager.Api;
using Xunit;

namespace RadiusManager.Tests;

public class ReconciliationAuthorizationTests
{
    private const string Path = "/api/lab-accounts/lab_0123456789ab/reconciliation";

    private static ClaimsPrincipal User(params string[] roles) =>
        new(new ClaimsIdentity(roles.Select(r => new Claim(ClaimTypes.Role, r)), "test"));

    [Theory]
    [InlineData("super-admin", true)]
    [InlineData("noc-operator", true)]
    [InlineData("auditor", true)]
    [InlineData("voucher-operator", false)]
    [InlineData("reseller", false)]
    [InlineData("unknown", false)]
    public void ReadUsesExistingLabRoles(string role, bool allowed)
    {
        Assert.Equal(allowed, AdminAuthorizationRules.IsAllowed(User(role), "GET", Path));
        if (role != "super-admin")
            Assert.False(AdminAuthorizationRules.IsAllowed(User(role), "POST", Path));
    }

    [Fact]
    public void ResellerAndMixedAuditorCannotInheritSharedAccess()
    {
        Assert.False(AdminAuthorizationRules.IsAllowed(User("reseller", "super-admin"), "GET", Path));
        Assert.False(AdminAuthorizationRules.IsAllowed(User("auditor", "noc-operator"), "GET", Path));
        Assert.False(AdminAuthorizationRules.IsAllowed(User("noc-operator"), "GET",
            "/api/lab-accounts/invalid/reconciliation"));
        Assert.False(AdminAuthorizationRules.IsAllowed(new ClaimsPrincipal(new ClaimsIdentity()), "GET", Path));
    }
}
