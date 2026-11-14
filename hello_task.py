import luigi


class HelloWorldTask(luigi.Task):
    """A simple Luigi task that writes 'Hello World' to a file."""

    # Optional parameter with a default value
    message = luigi.Parameter(default="Hello World!")

    def output(self):
        """Specifies the target that signals task completion."""
        return luigi.LocalTarget("output.txt")

    def run(self):
        """Executes the task logic."""
        print(f"Executing HelloWorldTask: {self.message}")
        with self.output().open("w") as f:
            f.write(f"{self.message}\n")


if __name__ == "__main__":
    # Runs the task using the local scheduler without needing a central Luigi daemon
    luigi.build([HelloWorldTask()], local_scheduler=True)

