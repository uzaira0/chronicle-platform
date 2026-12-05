// The server tests' 2026.12.4 collection install (schema V10, one study's Android and iPhone records) on the drill's
// database, so an update to V11 and its rollback run on the records V11 rewrites.
class V10CollectionDrill {
    public static void main(String[] args) {
        var install = new com.openlattice.chronicle.upgrades.V10CollectionInstall();
        install.install(args[0], args[1], args[2]);
        System.out.println("{\"study\": \"" + install.getStudy() + "\", \"iphone\": \"" + install.getIphone() + "\"}");
    }
}
